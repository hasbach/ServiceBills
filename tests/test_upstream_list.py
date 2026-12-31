"""Reading a whole upstream list: parsing, column choice, paging. The pages are
faked at the page.evaluate() boundary; the scripts themselves are covered by
frontend/src/utils/upstreamPageScripts.test.js. No portal access."""
import contextlib
from datetime import date, datetime
from types import SimpleNamespace

import pytest

import upstream_list as ul
import upstream_portal
import upstream_portal_krypton

TODAY = date(2026, 12, 30)


@pytest.mark.parametrize("text,expected", [
    ("18 USD", (18.0, "USD")), ("$18.50", (18.5, "USD")), ("USD 1,250.00", (1250.0, "USD")),
    ("18", (18.0, None)), ("18,5", (18.5, None)), ("1,600,000 L.L.", (1600000.0, "LBP")),
    ("1.600.000 LBP", (1600000.0, "LBP")), ("1.500 LBP", (1500.0, "LBP")), ("1,600,000 ل.ل", (1600000.0, "LBP")),
    ("٢٥ $", (25.0, "USD")), ("18.500", (18.5, None)), ("20 €", (20.0, "EUR")), ("15 GBP", (15.0, "GBP")),
    ("", None), (None, None), ("free", None), ("-5 USD", None), ("10M / 30GB", None), ("$5 / 1 LBP", None),
])
def test_parse_money(text, expected):
    assert ul.parse_money(text) == expected


def test_dates_are_read_the_same_way_down_the_list():
    # 05/01/2027 alone is ambiguous; 31/12/2026 in the same list settles it.
    assert ul.parse_dates(["05/01/2027 12:00", "31/12/2026"]) == [datetime(2027, 1, 5, 12), datetime(2026, 12, 31)]
    assert ul.parse_dates(["12/31/2026", "01/05/2027"]) == [datetime(2026, 12, 31), datetime(2027, 1, 5)]
    assert ul.parse_dates(["2027-01-05 23:59:59", "", "n/a", "12:00", None]) == [
        datetime(2027, 1, 5, 23, 59, 59), None, None, None, None]
    assert ul.parse_dates(["31/12/2026", "2027-01-05"])[1] == datetime(2027, 1, 5)


def _provider(product="krypton", **kw):
    return SimpleNamespace(**{"id": 1, "product": product, "portal_url": "https://example.test/login",
                              "portal_username": "u", "portal_password": "p", "plan_column": None,
                              "cost_column": None, **kw})


HEADERS = ["", "Username", "Status", "Expiry Date", "Service", "Reseller Price", "User Price"]


def _row(name, expiry="2026-12-30 12:00", status="Online", plan="10M", price="18 USD"):
    return ["Renew", name, status, expiry, plan, price, "30 USD"]


class FakePage:
    def __init__(self, evaluate):
        self.evaluate = evaluate
        self.closed = False

    def set_default_timeout(self, ms):
        pass

    def wait_for_selector(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        pass

    def goto(self, url, **k):
        self.url = url

    def fill(self, *a):
        pass

    def click(self, *a):
        pass


def _run(monkeypatch, provider, evaluate, usernames=()):
    page = FakePage(evaluate)
    browser = SimpleNamespace(new_page=lambda: page, close=lambda: setattr(page, "closed", True))

    @contextlib.contextmanager
    def fake_playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=lambda headless: browser))
    monkeypatch.setattr(ul, "sync_playwright", fake_playwright)
    monkeypatch.setattr(ul, "_EMPTY_AFTER_MS", 0)
    for adapter in (upstream_portal, upstream_portal_krypton):
        monkeypatch.setattr(adapter, "_login", lambda page, provider: None)
    result = ul.list_subscribers(provider, list(usernames), TODAY)
    assert page.closed
    return result


def _krypton(rows, headers=HEADERS, cap=1000, plans=()):
    def evaluate(js, arg):
        if js == ul.PRICE_LIST_JS:
            return {"has": True, "link": "https://example.test/plans" if plans else None, "read": list(plans)}[arg["action"]]
        n = arg["length"]
        shown = rows[arg["page"] * n:][:min(n, cap)]
        return {"headers": headers, "rows": shown, "total": len(rows), "pages": -(-len(rows) // n)}
    return evaluate


def test_krypton_reads_every_page_with_plan_and_reseller_price(monkeypatch):
    rows = [_row(f"user{i}") for i in range(230)]
    ok, result = _run(monkeypatch, _provider(), _krypton(rows))
    assert ok and result["complete"] and len(result["subscribers"]) == 230
    assert (result["plan_column"], result["cost_column"]) == ("Service", "Reseller Price")
    assert result["subscribers"][0] == {"username": "user0", "plan": "10M", "status": "near_expiry", "cost": 18.0,
                                        "currency": "USD", "expiry": datetime(2026, 12, 30, 12), "free_quota": False}


# The headings and prices the real portals show (Dec 30, 2026).
PLANS = {"headers": ["Service", "Price", "F.Q. Price", "Pool Price", "Plan Real Name", "Plan Selling Cost", "Edit"],
         "rows": [["5MB", "14 USD", "1 USD", "0", "5MB", "20", "Edit Info"],
                  ["4MB", "12 USD", "1 USD", "0", "4MB", "19", "Edit Info"], ["Old", "0 USD", "", "0", "", "", ""]]}


def test_krypton_cost_comes_from_the_plan_list_with_the_free_quota(monkeypatch):
    headers = ["Username", "Status", "Service", "Expiry Date", "F-Q", "Selling Price"]
    rows = [["a", "Online", "5MB", "2026-12-31 12:30:00", "ON", "0"], ["b", "Online", "5MB", "2026-12-31 12:30:00", "OFF", "0"],
            ["c", "Online", "9MB", "2026-12-31 12:30:00", "ON", "0"]]
    ok, result = _run(monkeypatch, _provider(), _krypton(rows, headers, plans=[PLANS]))
    assert ok and [s["cost"] for s in result["subscribers"]] == [15.0, 14.0, None]
    assert result["prices"] == {"5MB": [14.0, "USD"], "4MB": [12.0, "USD"]} and result["cost_column"] is None


def _new_krypton(rows, size=25):
    state = {"page": 1}
    headers = ["", "", "Full Name", "Username", "Status", "Service/Plan", "Expiry Date", "Free Quota"]

    def evaluate(js, arg):
        if js == ul.PRICE_LIST_JS:
            return False if arg["action"] == "has" else [{
                "headers": ["Service", "Price", "F.Q. Price", "Selling Cost"], "rows": [["SMART-5M", "15", "0", ""]]}]
        assert js == ul.KRYPTON_NEW_PAGE_JS
        if arg["action"] == "next":
            state["page"] = arg["page"]
            return {"clicked": True}
        shown = rows[(state["page"] - 1) * size:state["page"] * size]
        return {"loading": False, "headers": headers, "rows": [{"cells": r} for r in shown], "total": len(rows),
                "hasNext": state["page"] * size < len(rows)}
    return evaluate


def test_the_new_krypton_app_is_recognised_and_read(monkeypatch):
    rows = [["", "", "n", f"u{i}", "Online", "SMART-5M", "Jan 30, 2027, 02:00 PM", "ON"] for i in range(60)]
    rows.append(["", "", "n", "last", "Expired", "SMART-5M", "Dec 30, 2026, 02:00 PM", "ON"])
    ok, result = _run(monkeypatch, _provider(), _new_krypton(rows))
    assert ok and result["complete"] and len(result["subscribers"]) == 61 and result["plan_column"] == "Service/Plan"
    last = result["subscribers"][-1]
    assert (last["expiry"], last["status"], last["cost"]) == (datetime(2026, 12, 30, 14), "expired", 15.0)


def test_a_portal_address_typed_without_https_still_opens(monkeypatch):
    seen = []
    monkeypatch.setattr(ul, "_read_krypton", lambda page, provider, *a: seen.append(provider.portal_url) or (
        {}, [], {}, True))
    _run(monkeypatch, _provider(portal_url="portal.example.test"), None)
    assert seen == ["https://portal.example.test"]


def test_krypton_portal_that_caps_the_page_size_skips_nobody(monkeypatch):
    rows = [_row(f"user{i}") for i in range(230)]
    ok, result = _run(monkeypatch, _provider(), _krypton(rows, cap=50))
    assert ok and result["complete"] and len(result["subscribers"]) == 230


def test_retail_price_is_never_taken_as_the_cost(monkeypatch):
    headers = [h if h != "Reseller Price" else "Notes" for h in HEADERS]
    ok, result = _run(monkeypatch, _provider(), _krypton([_row("a")], headers))
    assert ok and result["cost_column"] is None and result["subscribers"][0]["cost"] is None
    assert "User Price" in result["headers"]  # offered to the owner


def test_owner_choice_wins_and_a_vanished_choice_is_not_guessed(monkeypatch):
    ok, result = _run(monkeypatch, _provider(cost_column="User Price"), _krypton([_row("a")]))
    assert result["cost_column"] == "User Price" and result["subscribers"][0]["cost"] == 30.0
    ok, result = _run(monkeypatch, _provider(cost_column="Gone"), _krypton([_row("a")]))
    assert ok and result["cost_column"] is None and result["subscribers"][0]["cost"] is None


@pytest.mark.parametrize("answer,reason", [
    ({"error": "timeout"}, "timeout"), ({"error": "no_table"}, "scrape_failed"),
    ({"headers": ["Name", "Date"], "rows": [["a", "b"]], "total": 1, "pages": 1}, "scrape_failed"),
    ({"headers": HEADERS, "rows": [_row("a", "soon"), _row("b", "?")], "total": 2, "pages": 1}, "scrape_failed"),
    ({"headers": HEADERS, "rows": [], "total": 0, "pages": 0}, "empty_list"),
])
def test_krypton_failures_are_reported_not_guessed(monkeypatch, answer, reason):
    assert _run(monkeypatch, _provider(), lambda js, arg: answer) == (False, reason)


@pytest.mark.parametrize("message,reason", [
    ("Page.goto: net::ERR_CONNECTION_REFUSED at https://example.test", "unreachable"),
    ("Page.goto: Timeout 20000ms exceeded.\nCall log:\n  - navigating to \"https://example.test/\"", "unreachable"),
    ("Page.wait_for_selector: Timeout 20000ms exceeded.", "timeout"),
    ("Execution context was destroyed", "scrape_failed"),
])
def test_a_page_that_never_opens_is_told_from_a_slow_or_changed_one(monkeypatch, message, reason):
    def evaluate(js, arg):
        raise (ul.PlaywrightTimeoutError if "Timeout" in message else ul.PlaywrightError)(message)
    assert _run(monkeypatch, _provider(), evaluate) == (False, reason)


def test_missing_credentials_never_open_a_browser(monkeypatch):
    monkeypatch.setattr(ul, "sync_playwright", lambda: pytest.fail("opened a browser"))
    assert ul.list_subscribers(_provider(portal_password=None), [], TODAY) == (False, "auth_failed")


PRO_HEADERS = ["Username", "Fullname", "Address", "Phone", "Reseller", "Service", "MAC", "IP", "Last Activity", "Expiry"]


def _pro_row(name, chip="chip bg-success"):
    return {"cells": [name, "n", "a", "p", "r", "10M", "", "", "", "2026-12-31 12:00"], "chip": chip}


TX_HEADERS = ["Date", "Type", "Username", "From → To", "Amount", "Balance", "Service", "Details"]


def _tx(kind, plan, amount):
    return {"cells": ["", kind, "u", "", amount, "", plan, ""], "chip": ""}


def _proradius(rows, pager=True, total=None, transactions=(), forecast=""):
    state = {"page": 1, "rows": None}

    def evaluate(js, arg):
        if js == ul.PRICE_LIST_JS:
            return forecast
        listed, headers = (list(transactions), TX_HEADERS) if state["rows"] == "tx" else (rows, PRO_HEADERS)
        if arg["action"] == "next":
            state["page"] = arg["page"]
            return {"clicked": pager}
        if arg["page"] == 1 and state["page"] != 1:  # the walk of the second list
            state.update(page=1, rows="tx")
            listed, headers = list(transactions), TX_HEADERS
        n = state["page"]
        return {"loading": False, "headers": headers, "rows": listed[(n - 1) * 10:n * 10], "total": total,
                "hasNext": pager and n * 10 < len(listed)}
    return evaluate


def test_proradius_walks_the_pages_and_prices_plans_from_their_renewals(monkeypatch):
    rows = [_pro_row(f"u{i}") for i in range(25)] + [_pro_row("off", "chip bg-danger")]
    moves = [_tx("Days", "—", "0.7"), _tx("Transfer", "—", "350"), _tx("Renew", "10M", "17"), _tx("Renew", "10M", "16")]
    ok, result = _run(monkeypatch, _provider("proradius"), _proradius(rows, transactions=moves))
    assert ok and result["complete"] and len(result["subscribers"]) == 26
    assert result["subscribers"][-1]["status"] == "offline"
    # The newest renewal's price; days added and money transferred are not prices.
    assert result["cost_column"] is None and result["prices"] == {"10M": [17.0, "USD"]}


@pytest.mark.parametrize("text,expected", [
    ("Renew forecast Customers expiring in the next 3 days and what their renewals bring 1 customers · $18.00 "
     "Today 0 users $0.00 Tomorrow 1 users $18.00 Day after 0 users $0.00", [(0, 0.0), (1, 18.0)]),
    ("RENEW FORECAST (NEXT 3 DAYS) TODAY 2 · $ 32 TOMORROW 0 · $ 0 DAY AFTER 0 · $ 0", [(2, 32.0), (0, 0.0)]),
    ("Dashboard, loading", None),
])
def test_proradius_forecast_is_read_from_both_versions(text, expected):
    assert ul._read_forecast(FakePage(lambda js, arg: text)) == expected


def test_forecast_prices_a_plan_only_when_it_counts_the_same_users():
    due = [{"plan": p, "expiry": datetime(2026, 12, 31, 16)} for p in ("A", "A", "B")]
    prices = {"B": [18.0, None]}
    ul._price_from_forecast(prices, [(0, 0.0), (3, 48.0)], due, TODAY)
    assert prices["A"] == [15.0, "USD"]
    prices = {"B": [18.0, None]}
    ul._price_from_forecast(prices, [(0, 0.0), (4, 66.0)], due, TODAY)
    ul._price_from_forecast(prices, None, due, TODAY)
    assert "A" not in prices


def test_proradius_without_a_usable_pager_looks_up_known_customers(monkeypatch):
    rows = [_pro_row(f"u{i}") for i in range(25)]
    asked = []

    def find(page, username):
        asked.append(username)
        if username == "gone":
            raise upstream_portal.SubscriberNotFound(username)
        cells = _pro_row(username)["cells"]
        return SimpleNamespace(locator=lambda sel: SimpleNamespace(all_inner_texts=lambda: cells))
    monkeypatch.setattr(upstream_portal, "_find_subscriber_row", find)
    monkeypatch.setattr(upstream_portal, "_parse_status", lambda row: "online")
    ok, result = _run(monkeypatch, _provider("proradius"), _proradius(rows, pager=False), ["u1", "u20", "gone"])
    assert ok and result["complete"] is False
    assert asked == ["u20", "gone"]
    assert len(result["subscribers"]) == 11
