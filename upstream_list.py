"""Reads a whole upstream portal's subscriber list: username, plan, expiry,
status and -- where the portal shows one -- the plan's cost. Feeds the
dashboard's upstream summary (upstream_costs.py). See
docs/superpowers/specs/2026-12-30-upstream-expiry-costs-design.md.

Read-only, like upstream_portal.py and upstream_portal_krypton.py whose login
and per-username lookup it reuses: it opens list pages and never touches Renew,
Block or anything inside a row. `list_subscribers` never raises.

What is confirmed on the real portals and what is not:
- Confirmed (Aug 2026 discovery): the logins, the Krypton DataTable
  (#example-1, 90 columns with 35 shown), PROradius' /users table with its
  Service and Expiry columns, 10 rows a page.
- NOT confirmed: the names of Krypton's plan and cost columns, whether any page
  outside the Renew window shows the reseller's cost, and PROradius' pagination
  markup. So columns are found by their heading, the headings are kept for the
  owner to pick from, and anything not found is left empty instead of guessed.
"""
import logging
import os
import re
from datetime import datetime
from urllib.parse import urljoin

from dateutil import parser as date_parser
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

import upstream_portal
import upstream_portal_krypton

logger = logging.getLogger(__name__)

READABLE_PRODUCTS = ('proradius', 'krypton')
_PAGE_LENGTH = 100
_MAX_PAGES = 100
_DRAW_TIMEOUT_MS = 20_000
# Per-username lookups when a PROradius list can't be paged to its end.
_MAX_LOOKUPS = 300

_JS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'upstream_js')


def _js(name):
    with open(os.path.join(_JS_DIR, name), encoding='utf-8') as f:
        return re.sub(r'^\s*//.*\n', '', f.read(), flags=re.M).strip()


KRYPTON_PAGE_JS = _js('krypton_page.js')
PRORADIUS_PAGE_JS = _js('proradius_page.js')
PRICE_LIST_JS = _js('price_list.js')

USERNAME_HEADERS = ('username', 'user name')
EXPIRY_HEADERS = ('expiry date', 'expiry', 'expiration', 'expiration date', 'expires', 'expires on')
STATUS_HEADERS = ('status',)
PLAN_HEADERS = ('service', 'service name', 'plan', 'plan name', 'package', 'package name', 'profile', 'offer')
# What the reseller pays comes before a bare "price". A heading for what the
# end customer pays (user/sell/retail price) is never picked by itself.
COST_HEADERS = ('reseller price', 'reseller cost', 'dealer price', 'my price', 'my cost', 'cost', 'cost price',
                'buy price', 'purchase price', 'renew price', 'refill price', 'service cost', 'service price',
                'plan cost', 'plan price', 'price')
PRICE_PAGE_LINKS = ('list services', 'services', 'service list', 'list plans', 'plans', 'packages')
PRICE_NAME_HEADERS = ('service', 'service name', 'name', 'plan', 'plan name', 'package', 'package name')


class ListUnreadable(Exception):
    """The page opened but doesn't look like a subscriber list any more."""


def norm(text):
    return re.sub(r'[\s_]+', ' ', str(text or '')).strip().casefold()


def find_column(headers, wanted):
    """Index of the first of `wanted` that is a heading in `headers`, or None."""
    names = [norm(h) for h in headers]
    for name in wanted:
        if norm(name) in names:
            return names.index(norm(name))
    return None


_ARABIC_DIGITS = str.maketrans('٠١٢٣٤٥٦٧٨٩٫٬', '0123456789.,')
_CURRENCY_MARKS = (
    ('USD', r'us\$|usd|\$|دولار'),
    ('LBP', r'l\.?\s?b\.?\s?p\.?|l\.\s?l\.?|ll|ل\s?\.\s?ل\.?|ليرة'),
    ('EUR', r'eur|€'),
)


def parse_money(text):
    """'$18', '18 USD', '1,600,000 L.L.' -> (18.0, 'USD'), ... or None when it
    isn't clearly an amount. Currency is None when the page doesn't say."""
    raw = str(text or '').translate(_ARABIC_DIGITS).strip()
    if not raw:
        return None
    rest, currency = raw.casefold(), None
    for code, pattern in _CURRENCY_MARKS:
        stripped, hits = re.subn(pattern, ' ', rest)
        if hits:
            if currency:
                return None  # two currencies in one cell: don't guess
            rest, currency = stripped, code
    rest = rest.strip()
    other = re.fullmatch(r'([a-z]{3})\s*([\d.,\s]+)|([\d.,\s]+)\s*([a-z]{3})', rest)
    if other and not currency:
        currency = (other.group(1) or other.group(4)).upper()
        rest = other.group(2) or other.group(3)
    digits = re.sub(r'\s', '', rest)
    if not re.fullmatch(r'\d[\d.,]*', digits):
        return None
    commas, dots = digits.count(','), digits.count('.')
    if commas and dots:
        decimal = max(',', '.', key=digits.rfind)
        digits = digits.replace(',' if decimal == '.' else '.', '').replace(decimal, '.')
    elif commas or dots:
        mark = ',' if commas else '.'
        groups = digits.split(mark)
        grouped = all(len(g) == 3 for g in groups[1:])
        # "1,600" is grouped; "18.500" is a decimal unless pounds, which have none.
        thousands = grouped and (len(groups) > 2 or mark == ',' or currency == 'LBP')
        if not thousands and len(groups) > 2:
            return None
        digits = digits.replace(mark, '' if thousands else '.')
    try:
        return float(digits), currency
    except ValueError:
        return None


def parse_dates(texts):
    """Parse one list's expiry cells together, because 05/01/2027 alone doesn't
    say which part is the day: any cell with a first number above 12 settles it
    for the whole list. Unreadable or empty cells become None."""
    texts = [str(t or '').translate(_ARABIC_DIGITS).strip() for t in texts]
    day_first = any(
        m and int(m.group(1)) > 12 for m in (re.match(r'(\d{1,2})[/.-]\d{1,2}[/.-]\d{2,4}\b', t) for t in texts))
    out = []
    for text in texts:
        value = None
        if re.search(r'\d', text):
            try:
                iso = re.match(r'\d{4}\D', text)  # dayfirst would swap 2027-01-05 too
                value = date_parser.parse(text, dayfirst=day_first and not iso, default=datetime(1, 1, 1))
                value = value.replace(tzinfo=None) if value.year > 2000 else None
            except (ValueError, OverflowError):
                value = None
        out.append(value)
    return out


def _pick(headers, chosen, defaults):
    """The owner's chosen heading, else the first default that exists. A chosen
    heading that has gone missing is NOT replaced by a guess."""
    if chosen:
        return find_column(headers, (chosen,))
    return find_column(headers, defaults)


def _cell(cells, index):
    return cells[index].strip() if index is not None and index < len(cells) else ''


def _subscriber(username, plan, expiry, status, cost_text):
    money = parse_money(cost_text)
    # A zero price is what a portal shows when no price is set, not a cost.
    cost, currency = money if money and money[0] > 0 else (None, None)
    return {'username': username, 'plan': plan or None, 'expiry': expiry, 'status': status,
            'cost': cost, 'currency': currency}


def _build(headers, rows, statuses, provider, today):
    """Rows of cell texts -> subscribers. `statuses` maps a row's cells to a status."""
    user_col = find_column(headers, USERNAME_HEADERS)
    expiry_col = find_column(headers, EXPIRY_HEADERS)
    if user_col is None or expiry_col is None:
        raise ListUnreadable(f"no username/expiry heading among {headers[:40]}")
    plan_col = _pick(headers, provider.plan_column, PLAN_HEADERS)
    cost_col = _pick(headers, provider.cost_column, COST_HEADERS)
    rows = [(cells, status) for cells, status in zip(rows, statuses) if _cell(cells, user_col)]
    expiries = parse_dates([_cell(cells, expiry_col) for cells, _ in rows])
    if rows and sum(e is not None for e in expiries) * 2 < len(rows):
        raise ListUnreadable('most expiry dates could not be read')
    found = {}
    for (cells, status), expiry in zip(rows, expiries):
        username = _cell(cells, user_col)
        found[username] = _subscriber(username, _cell(cells, plan_col), expiry, status, _cell(cells, cost_col))
    return found, {
        'plan_column': headers[plan_col] if plan_col is not None else None,
        'cost_column': headers[cost_col] if cost_col is not None else None,
    }


def _read_krypton(page, provider, usernames, today):
    upstream_portal_krypton._login(page, provider)
    headers, rows, total, number, length = None, [], None, 0, _PAGE_LENGTH
    while number < _MAX_PAGES:
        got = page.evaluate(KRYPTON_PAGE_JS, {'page': number, 'length': length, 'timeoutMs': _DRAW_TIMEOUT_MS})
        if got.get('error') == 'timeout':
            raise PlaywrightTimeoutError(f'page {number + 1} of the list did not load')
        if got.get('error'):
            raise ListUnreadable(got['error'])
        headers = headers or got['headers']
        if got['headers'] != headers:
            raise ListUnreadable('headings changed between pages')
        if number == 0 and 0 < len(got['rows']) < min(length, got['total']):
            # The portal sends fewer rows than asked. Page by what it really
            # sends, or every page would skip the difference.
            length = len(got['rows'])
            continue
        rows += got['rows']
        total, number = got['total'], number + 1
        if number >= got['pages'] or not got['rows']:
            break
    status_col = find_column(headers, STATUS_HEADERS)
    statuses = [upstream_portal_krypton.status_from_text(_cell(cells, status_col)) for cells in rows]
    found, used = _build(headers, rows, statuses, provider, today)
    for sub in found.values():
        sub['status'] = upstream_portal_krypton._apply_near_expiry_override(sub['status'], sub['expiry'], today)
    return found, headers, used, len(found) >= (total or 0)


def _read_proradius(page, provider, usernames, today):
    adapter = upstream_portal
    adapter._login(page, provider)
    price_link = page.evaluate(PRICE_LIST_JS, {'action': 'link', 'names': list(PRICE_PAGE_LINKS)})
    adapter._goto_subscriber_list(page, provider)
    page.wait_for_selector(f"{adapter.SUBSCRIBER_TABLE_SELECTOR} tbody tr", timeout=adapter._TIMEOUT_MS)
    number, rows, headers, total, complete = 1, [], None, None, False
    seen = None
    while number <= _MAX_PAGES:
        got = _wait_for_new_page(page, number, seen)
        if got.get('error'):
            raise ListUnreadable(got['error'])
        headers, total = headers or got['headers'], got['total'] if got['total'] is not None else total
        seen = [r['cells'] for r in got['rows']]
        rows += got['rows']
        if not got['hasNext']:
            # The end only when the portal's own total agrees, or when there is
            # no sign of more than one short page.
            complete = len(rows) >= total if total is not None else (number > 1 or len(rows) < 10)
            break
        number += 1
        if not page.evaluate(PRORADIUS_PAGE_JS, {'action': 'next', 'page': number})['clicked']:
            break
    statuses = [_chip_status(r['chip']) for r in rows]
    found, used = _build(headers, [r['cells'] for r in rows], statuses, provider, today)
    if not complete:
        _look_up_rest(page, provider, usernames, found, headers, today)
    if used['cost_column'] is None and not provider.cost_column:
        used['prices'] = _read_price_page(page, price_link)
    return found, headers, used, complete


def _chip_status(css_class):
    for needle, status in upstream_portal._STATUS_CLASS_MAP:
        if needle in css_class:
            return status
    return 'unknown'


def _wait_for_new_page(page, number, seen):
    """The rows of page `number`, waiting for them to replace the last page's."""
    waited = 0
    while True:
        got = page.evaluate(PRORADIUS_PAGE_JS, {'action': 'read', 'page': number})
        if got.get('error') or seen is None or [r['cells'] for r in got['rows']] != seen:
            return got
        if waited >= _DRAW_TIMEOUT_MS:
            raise PlaywrightTimeoutError(f'page {number} of the list did not load')
        page.wait_for_timeout(250)
        waited += 250


def _look_up_rest(page, provider, usernames, found, headers, today):
    """The list couldn't be read to its end, so look up the customers that
    ServiceBills knows by the portal's own search, as the status sync does."""
    for username in [u for u in usernames if u not in found][:_MAX_LOOKUPS]:
        try:
            upstream_portal._goto_subscriber_list(page, provider)
            row = upstream_portal._find_subscriber_row(page, username)
            cells = [c.strip() for c in row.locator('td').all_inner_texts()]
            one, _ = _build(headers, [cells], [upstream_portal._parse_status(row)], provider, today)
            found.update(one)
        except (upstream_portal.SubscriberNotFound, upstream_portal.AmbiguousSubscriberMatch, ListUnreadable):
            continue


def _read_price_page(page, link):
    """{plan name: [amount, currency]} from the portal's own plan list, or {}.
    Never fails the read: the subscribers are already in hand."""
    if not link:
        return {}
    try:
        page.goto(link, timeout=upstream_portal._TIMEOUT_MS, wait_until='domcontentloaded')
        page.wait_for_selector('table tbody tr', timeout=upstream_portal._TIMEOUT_MS)
        for table in page.evaluate(PRICE_LIST_JS, {'action': 'read', 'names': []}):
            name_col = find_column(table['headers'], PRICE_NAME_HEADERS)
            cost_col = find_column(table['headers'], COST_HEADERS)
            if name_col is None or cost_col is None:
                continue
            prices = {}
            for cells in table['rows']:
                money = parse_money(_cell(cells, cost_col))
                if _cell(cells, name_col) and money and money[0] > 0:
                    prices[_cell(cells, name_col)] = list(money)
            return prices
    except Exception as e:
        logger.info('No plan price page read: %s', e)
    return {}


def list_subscribers(provider, usernames, today):
    """Log in once and read the provider's whole list.

    `provider` needs product, portal_url, portal_username, portal_password,
    plan_column and cost_column; `usernames` are the ones ServiceBills links to
    it. Returns (True, {'subscribers': [...], 'headers': [...], 'plan_column',
    'cost_column', 'prices', 'complete': bool}) or (False, reason), with the
    same reasons as the per-customer sync plus 'empty_list'."""
    if not provider.portal_url or not provider.portal_username or not provider.portal_password:
        return False, 'auth_failed'
    krypton = provider.product == 'krypton'
    adapter = upstream_portal_krypton if krypton else upstream_portal
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(adapter._TIMEOUT_MS)
                read = _read_krypton if krypton else _read_proradius
                found, headers, used, complete = read(page, provider, usernames, today)
            finally:
                browser.close()
    except adapter.LoginFailed as e:
        logger.warning('Upstream list: login failed for provider %s: %s', provider.id, e)
        return False, 'auth_failed'
    except PlaywrightTimeoutError as e:
        logger.warning('Upstream list: timed out for provider %s: %s', provider.id, e)
        return False, 'timeout'
    except (ListUnreadable, PlaywrightError) as e:
        logger.warning('Upstream list: unreadable for provider %s: %s', provider.id, e)
        # net::ERR_... is the network (site down, refused, no such address), not the page.
        return False, 'timeout' if 'net::ERR' in str(e) else 'scrape_failed'
    except Exception:
        logger.exception('Upstream list: unexpected error for provider %s', provider.id)
        return False, 'scrape_failed'
    if not found:
        return False, 'empty_list'
    return True, {'subscribers': list(found.values()), 'headers': [h for h in headers if h],
                  'plan_column': used['plan_column'], 'cost_column': used['cost_column'],
                  'prices': used.get('prices') or {}, 'complete': complete}
