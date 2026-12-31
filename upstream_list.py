"""Reads a whole upstream portal's subscriber list: username, plan, expiry,
status and -- where the portal shows one -- the plan's cost. Feeds the
dashboard's upstream summary (upstream_costs.py). See
docs/superpowers/specs/2026-12-30-upstream-expiry-costs-design.md.

Read-only, like upstream_portal.py and upstream_portal_krypton.py whose login
and per-username lookup it reuses: it opens list pages and never touches Renew,
Refill, Block or anything inside a row. `list_subscribers` never raises.

What each portal showed on Dec 30, 2026 (looked at signed in, read only):
- Krypton, classic (MYISP, Farah Net): the DataTable #example-1. The list has no
  cost ("Selling Price" is the reseller's own, and was 0). Plans > List Plans has
  one: "Price" is what a refill takes from the reseller's balance, and "F.Q.
  Price" is taken as well for a subscriber whose F-Q (free quota) is ON. Both
  were matched against the portal's transaction report.
- Krypton, new (Smart Networks, since Dec 2026): a React app with another login
  page, list and "My Plans Summary", but the same plan columns.
- PROradius (Terra 4.29, Northern 5.25): columns differ between the two, their
  data-key names don't. No page lists what the reseller pays per plan; List
  Transactions shows it for each renewal of the current month, and the
  dashboard's "Renew forecast" gives a total for today and tomorrow.
Columns are found by their heading, the headings are kept for the owner to pick
from, and anything not found is left empty instead of guessed.
"""
import logging
import os
import re
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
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
_EMPTY_AFTER_MS = 3_000
# Per-username lookups when a PROradius list can't be paged to its end.
_MAX_LOOKUPS = 300
_MAX_LOOKUP_SECONDS = 300

_JS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'upstream_js')


def _js(name):
    with open(os.path.join(_JS_DIR, name), encoding='utf-8') as f:
        return re.sub(r'^\s*//.*\n', '', f.read(), flags=re.M).strip()


KRYPTON_PAGE_JS = _js('krypton_page.js')
KRYPTON_NEW_PAGE_JS = _js('krypton_new_page.js')
PRORADIUS_PAGE_JS = _js('proradius_page.js')
PRICE_LIST_JS = _js('price_list.js')

USERNAME_HEADERS = ('username', 'user name')
EXPIRY_HEADERS = ('expiry date', 'expiry', 'expiration', 'expiration date', 'expires', 'expires on')
STATUS_HEADERS = ('status',)
PLAN_HEADERS = ('service', 'service name', 'service/plan', 'plan', 'plan name', 'package', 'package name', 'profile', 'offer')
# What the reseller pays comes before a bare "price". A heading for what the
# end customer pays (user/sell/retail price) is never picked by itself.
COST_HEADERS = ('reseller price', 'reseller cost', 'dealer price', 'my price', 'my cost', 'cost', 'cost price',
                'buy price', 'purchase price', 'renew price', 'refill price', 'service cost', 'service price',
                'plan cost', 'plan price', 'price')
FREE_QUOTA_HEADERS = ('f-q', 'free quota')
FREE_QUOTA_PRICE_HEADERS = ('f.q. price', 'free quota price')
PRICE_PAGE_LINKS = ('list plans', 'plans')  # classic Krypton's menu
# The new Krypton app (Smart Networks).
NEW_LOGIN_USERNAME_SELECTOR = 'input[placeholder*="username" i]'
NEW_LOGIN_PASSWORD_SELECTOR = 'input[type="password"]'
NEW_LOGIN_SUBMIT_SELECTOR = 'button:has-text("Sign In")'
NEW_LIST_PATH = '/dashboard/users/list'
NEW_PLANS_PATH = '/dashboard/plans/my-plans-summary'
# PROradius: the reseller's own money movements, newest first.
TRANSACTIONS_PATH = '/transactions/list'
_MAX_TRANSACTION_PAGES = 30
# Some of these pages print bare numbers; the same portals show "$" elsewhere.
_PORTAL_CURRENCY = 'USD'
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


def _subscriber(username, plan, expiry, status, cost_text, free_quota=False):
    money = parse_money(cost_text)
    # A zero price is what a portal shows when no price is set, not a cost.
    cost, currency = money if money and money[0] > 0 else (None, None)
    return {'username': username, 'plan': plan or None, 'expiry': expiry, 'status': status,
            'cost': cost, 'currency': currency, 'free_quota': free_quota}


def _build(headers, rows, statuses, provider, today):
    """Rows of cell texts -> subscribers. `statuses` maps a row's cells to a status."""
    user_col = find_column(headers, USERNAME_HEADERS)
    expiry_col = find_column(headers, EXPIRY_HEADERS)
    if user_col is None or expiry_col is None:
        raise ListUnreadable(f"no username/expiry heading among {headers[:40]}")
    plan_col = _pick(headers, provider.plan_column, PLAN_HEADERS)
    cost_col = _pick(headers, provider.cost_column, COST_HEADERS)
    quota_col = find_column(headers, FREE_QUOTA_HEADERS)
    rows = [(cells, status) for cells, status in zip(rows, statuses) if _cell(cells, user_col)]
    expiries = parse_dates([_cell(cells, expiry_col) for cells, _ in rows])
    if rows and sum(e is not None for e in expiries) * 2 < len(rows):
        raise ListUnreadable('most expiry dates could not be read')
    found = {}
    for (cells, status), expiry in zip(rows, expiries):
        username = _cell(cells, user_col)
        found[username] = _subscriber(username, _cell(cells, plan_col), expiry, status, _cell(cells, cost_col),
                                      norm(_cell(cells, quota_col)) == 'on')
    return found, {
        'plan_column': headers[plan_col] if plan_col is not None else None,
        'cost_column': headers[cost_col] if cost_col is not None else None,
    }


def _read_krypton(page, provider, usernames, today):
    page.goto(provider.portal_url, timeout=upstream_portal_krypton._TIMEOUT_MS, wait_until='domcontentloaded')
    page.wait_for_selector(NEW_LOGIN_PASSWORD_SELECTOR, timeout=upstream_portal_krypton._TIMEOUT_MS)
    if page.evaluate(PRICE_LIST_JS, {'action': 'has', 'names': [upstream_portal_krypton.LOGIN_USERNAME_SELECTOR]}):
        upstream_portal_krypton._login(page, provider)
        price_link = page.evaluate(PRICE_LIST_JS, {'action': 'link', 'names': list(PRICE_PAGE_LINKS)})
        headers, rows, total = _walk_krypton(page)
        complete = None
    else:
        _login_new_krypton(page, provider)
        price_link = urljoin(provider.portal_url, NEW_PLANS_PATH)
        page.goto(urljoin(provider.portal_url, NEW_LIST_PATH), timeout=upstream_portal_krypton._TIMEOUT_MS,
                  wait_until='domcontentloaded')
        headers, got, total, complete = _walk(page, KRYPTON_NEW_PAGE_JS)
        rows = [r['cells'] for r in got]
    status_col = find_column(headers, STATUS_HEADERS)
    statuses = [upstream_portal_krypton.status_from_text(_cell(cells, status_col)) for cells in rows]
    found, used = _build(headers, rows, statuses, provider, today)
    for sub in found.values():
        sub['status'] = upstream_portal_krypton._apply_near_expiry_override(sub['status'], sub['expiry'], today)
    if used['cost_column'] is None and not provider.cost_column:
        prices = _read_price_page(page, price_link)
        used['prices'] = {name: [amount, currency] for name, (amount, currency, _) in prices.items()}
        _price_subscribers(found, prices)
    if complete is None:
        complete = len(found) >= (total or 0)
    return found, headers, used, complete


def _login_new_krypton(page, provider):
    """Same rule as upstream_portal_krypton._login: anything other than reaching
    the signed-in app is a failed login, and no challenge is ever worked."""
    page.fill(NEW_LOGIN_USERNAME_SELECTOR, provider.portal_username)
    page.fill(NEW_LOGIN_PASSWORD_SELECTOR, provider.portal_password)
    page.click(NEW_LOGIN_SUBMIT_SELECTOR)
    try:
        page.wait_for_selector(f'a[href="{NEW_LIST_PATH}"]', timeout=upstream_portal_krypton._TIMEOUT_MS)
    except PlaywrightTimeoutError:
        raise upstream_portal_krypton.LoginFailed('Login did not reach the signed-in app')


def _walk_krypton(page):
    """Every row of a classic Krypton list, through its DataTables API."""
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
    return headers, rows, total


def _price_subscribers(found, prices):
    """A refill costs the plan's price, plus the free quota's where it's on."""
    by_name = {norm(name): price for name, price in prices.items()}
    for sub in found.values():
        price = by_name.get(norm(sub['plan']))
        if price:
            amount, currency, quota = price
            sub['cost'] = round(amount + (quota if sub['free_quota'] else 0), 2)
            sub['currency'] = currency


def _walk(page, script, enough=None, max_pages=_MAX_PAGES):
    """Every row of a list that is paged by its own page buttons:
    (headers, rows, the portal's own total or None, read to the end?).
    `enough(headers, rows)` may end it early."""
    number, rows, headers, total, seen = 1, [], None, None, None
    while True:
        got = _wait_for_new_page(page, script, number, seen)
        if got.get('error'):
            raise ListUnreadable(got['error'])
        headers, total = headers or got['headers'], got['total'] if got['total'] is not None else total
        seen = [r['cells'] for r in got['rows']]
        rows += got['rows']
        if not got['hasNext']:
            # The end only when the portal's own total agrees, or when there is
            # no sign of more than one short page.
            return headers, rows, total, (len(rows) >= total if total is not None else number > 1 or len(rows) < 10)
        number += 1
        if number > max_pages or (enough and enough(headers, rows)) \
                or not page.evaluate(script, {'action': 'next', 'page': number})['clicked']:
            return headers, rows, total, False


def _read_proradius(page, provider, usernames, today):
    adapter = upstream_portal
    adapter._login(page, provider)
    forecast = _read_forecast(page)
    adapter._goto_subscriber_list(page, provider)
    page.wait_for_selector(f"{adapter.SUBSCRIBER_TABLE_SELECTOR} tbody tr", timeout=adapter._TIMEOUT_MS)
    headers, rows, _, complete = _walk(page, PRORADIUS_PAGE_JS)
    found, used = _build(headers, [r['cells'] for r in rows], [_chip_status(r) for r in rows], provider, today)
    if not complete:
        _look_up_rest(page, provider, usernames, found, headers, today)
    if used['cost_column'] is None and not provider.cost_column:
        prices = _read_renewal_prices(page, provider, {
            norm(s['plan']) for s in found.values() if s['plan'] and s['expiry'] and s['expiry'].date() >= today})
        if complete:
            _price_from_forecast(prices, forecast, found.values(), today)
        used['prices'] = prices
    return found, headers, used, complete


def _read_renewal_prices(page, provider, wanted):
    """{plan: [amount, currency]} from what the portal charged for the latest
    renewal of each plan. It lists the current month, so early in a month some
    plans are missing (upstream_costs.py then keeps the last price it saw).
    Never fails the read: the subscribers are already in hand."""
    prices = {}

    def collect(headers, rows):
        kind, plan, amount = (find_column(headers, (h,)) for h in ('type', 'service', 'amount'))
        if None in (kind, plan, amount):
            return True
        for r in rows:
            money, name = parse_money(_cell(r['cells'], amount)), _cell(r['cells'], plan)
            if norm(_cell(r['cells'], kind)) == 'renew' and re.search(r'\w', name) and money and money[0] > 0:
                prices.setdefault(name, [money[0], money[1] or _PORTAL_CURRENCY])
        return wanted <= {norm(n) for n in prices}

    try:
        page.goto(urljoin(provider.portal_url, TRANSACTIONS_PATH), timeout=upstream_portal._TIMEOUT_MS)
        page.wait_for_selector('table tbody tr', timeout=upstream_portal._TIMEOUT_MS)
        headers, rows, _, _ = _walk(page, PRORADIUS_PAGE_JS, enough=collect, max_pages=_MAX_TRANSACTION_PAGES)
        collect(headers, rows)
    except Exception as e:
        logger.info('No renewal prices read: %s', e)
    return prices


_FORECAST_DAY = r'\s*(\d+)\s*(?:users?)?\s*·?\s*\$\s*([\d.,]*\d)'


def _read_forecast(page):
    """The dashboard's "Renew forecast": [(users, amount) today, tomorrow], or None."""
    try:
        for _ in range(20):
            text = page.evaluate(PRICE_LIST_JS, {'action': 'text', 'names': []})
            m = re.search(r'renew forecast.{0,250}?today' + _FORECAST_DAY + r'\s*tomorrow' + _FORECAST_DAY,
                          text, re.I | re.S)
            if m:
                return [(int(m.group(i)), parse_money(m.group(i + 1))[0]) for i in (1, 3)]
            page.wait_for_timeout(250)
    except Exception as e:
        logger.info('No renew forecast read: %s', e)
    return None


def _price_from_forecast(prices, forecast, subscribers, today):
    """When exactly one plan of a day has no price yet, the portal's own total
    for that day gives it. Only if both count the same users."""
    for (users, amount), day in zip(forecast or [], (today, today + timedelta(days=1))):
        due = [s['plan'] for s in subscribers if s['expiry'] and s['expiry'].date() == day]
        known = {norm(n): p[0] for n, p in prices.items()}
        missing = [p for p in due if norm(p) not in known]
        if len(due) != users or None in due or len({norm(p) for p in missing}) != 1:
            continue
        price = (amount - sum(known.get(norm(p), 0) for p in due)) / len(missing)
        if price > 0:
            prices[missing[0]] = [round(price, 2), _PORTAL_CURRENCY]


def _chip_status(row):
    for needle, status in upstream_portal._STATUS_CLASS_MAP:
        if needle in row['chip']:
            return status
    return upstream_portal_krypton.status_from_text(row.get('status') or '')


def _wait_for_new_page(page, script, number, seen):
    """The rows of page `number`, once loaded and different from the last page's."""
    start = time.monotonic()
    while True:
        got = page.evaluate(script, {'action': 'read', 'page': number})
        waited = (time.monotonic() - start) * 1000
        if got.get('error'):
            return got
        if not got.get('loading') and [r['cells'] for r in got['rows']] != seen:
            # "No data" can flash by before the rows come, so it has to stay.
            if got['rows'] or (number == 1 and waited >= _EMPTY_AFTER_MS):
                return got
        if waited > _DRAW_TIMEOUT_MS:
            raise PlaywrightTimeoutError(f'page {number} of the list did not load')
        page.wait_for_timeout(250)


def _look_up_rest(page, provider, usernames, found, headers, today):
    """The list couldn't be read to its end, so look up the customers that
    ServiceBills knows by the portal's own search, as the status sync does."""
    end = time.monotonic() + _MAX_LOOKUP_SECONDS
    for username in [u for u in usernames if u not in found][:_MAX_LOOKUPS]:
        if time.monotonic() > end:
            return
        try:
            upstream_portal._goto_subscriber_list(page, provider)
            row = upstream_portal._find_subscriber_row(page, username)
            cells = [c.strip() for c in row.locator('td').all_inner_texts()]
            one, _ = _build(headers, [cells], [upstream_portal._parse_status(row)], provider, today)
            found.update(one)
        except (upstream_portal.SubscriberNotFound, upstream_portal.AmbiguousSubscriberMatch, ListUnreadable):
            continue


def _read_price_page(page, link):
    """{plan: (amount, currency, free quota amount)} from a Krypton plan list, or
    {}. Never fails the read: the subscribers are already in hand."""
    if not link:
        return {}
    try:
        page.goto(link, timeout=upstream_portal_krypton._TIMEOUT_MS, wait_until='domcontentloaded')
        page.wait_for_selector('table tbody tr', timeout=upstream_portal_krypton._TIMEOUT_MS)
        for _ in range(20):  # the new app fills its table after drawing it
            for table in page.evaluate(PRICE_LIST_JS, {'action': 'read', 'names': []}):
                prices = _prices_in(table)
                if prices:
                    return prices
            page.wait_for_timeout(250)
    except Exception as e:
        logger.info('No plan price page read: %s', e)
    return {}


def _prices_in(table):
    name_col = find_column(table['headers'], PRICE_NAME_HEADERS)
    cost_col = find_column(table['headers'], COST_HEADERS)
    quota_col = find_column(table['headers'], FREE_QUOTA_PRICE_HEADERS)
    if name_col is None or cost_col is None:
        return {}
    prices = {}
    for cells in table['rows']:
        money = parse_money(_cell(cells, cost_col))
        if _cell(cells, name_col) and money and money[0] > 0:
            quota = parse_money(_cell(cells, quota_col))
            prices[_cell(cells, name_col)] = (money[0], money[1] or _PORTAL_CURRENCY, quota[0] if quota else 0)
    return prices


def _never_opened(error):
    """True when a page never came, so the cause is between this server and the
    portal (blocked, down, no such address) and not in how the page is read."""
    text = str(error)
    return text.startswith('Page.goto: Timeout') or 'net::ERR' in text


def list_subscribers(provider, usernames, today):
    """Log in once and read the provider's whole list.

    `provider` needs product, portal_url, portal_username, portal_password,
    plan_column and cost_column; `usernames` are the ones ServiceBills links to
    it. Returns (True, {'subscribers': [...], 'headers': [...], 'plan_column',
    'cost_column', 'prices', 'complete': bool}) or (False, reason), with the
    same reasons as the per-customer sync plus 'empty_list' and 'unreachable'."""
    if not provider.portal_url or not provider.portal_username or not provider.portal_password:
        return False, 'auth_failed'
    if not re.match(r'https?://', provider.portal_url, re.I):  # typed as a bare "portal.example.net"
        provider = SimpleNamespace(**{**vars(provider), 'portal_url': 'https://' + provider.portal_url.strip()})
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
        return False, 'unreachable' if _never_opened(e) else 'timeout'
    except (ListUnreadable, PlaywrightError) as e:
        logger.warning('Upstream list: unreadable for provider %s: %s', provider.id, e)
        return False, 'unreachable' if _never_opened(e) else 'scrape_failed'
    except Exception:
        logger.exception('Upstream list: unexpected error for provider %s', provider.id)
        return False, 'scrape_failed'
    if not found:
        return False, 'empty_list'
    return True, {'subscribers': list(found.values()), 'headers': [h for h in headers if h],
                  'plan_column': used['plan_column'], 'cost_column': used['cost_column'],
                  'prices': used.get('prices') or {}, 'complete': complete}
