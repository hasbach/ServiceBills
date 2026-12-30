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


def _run(monkeypatch, provider, evaluate, usernames=()):
    page = FakePage(evaluate)
    browser = SimpleNamespace(new_page=lambda: page, close=lambda: setattr(page, "closed", True))

    @contextlib.contextmanager
    def fake_playwright():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=lambda headless: browser))
    monkeypatch.setattr(ul, "sync_playwright", fake_playwright)
    for adapter in (upstream_portal, upstream_portal_krypton):
        monkeypatch.setattr(adapter, "_login", lambda page, provider: None)
    result = ul.list_subscribers(provider, list(usernames), TODAY)
    assert page.closed
    return result


def _krypton(rows, headers=HEADERS, cap=1000):
    def evaluate(js, arg):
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
                                        "currency": "USD", "expiry": datetime(2026, 12, 30, 12)}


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
    ("Page.goto: net::ERR_CONNECTION_REFUSED at https://example.test", "timeout"),
    ("Execution context was destroyed", "scrape_failed"),
])
def test_a_site_that_is_down_is_not_called_a_changed_page(monkeypatch, message, reason):
    def evaluate(js, arg):
        raise ul.PlaywrightError(message)
    assert _run(monkeypatch, _provider(), evaluate) == (False, reason)


def test_missing_credentials_never_open_a_browser(monkeypatch):
    monkeypatch.setattr(ul, "sync_playwright", lambda: pytest.fail("opened a browser"))
    assert ul.list_subscribers(_provider(portal_password=None), [], TODAY) == (False, "auth_failed")


PRO_HEADERS = ["Username", "Fullname", "Address", "Phone", "Reseller", "Service", "MAC", "IP", "Last Activity", "Expiry"]


def _pro_row(name, chip="chip bg-success"):
    return {"cells": [name, "n", "a", "p", "r", "10M", "", "", "", "2026-12-31 12:00"], "chip": chip}


def _proradius(rows, pager=True, total=None, tables=()):
    state = {"page": 1}

    def evaluate(js, arg):
        if js == ul.PRICE_LIST_JS:
            return "https://example.test/services" if arg["action"] == "link" and tables else list(tables) or None
        if arg["action"] == "next":
            state["page"] = arg["page"]
            return {"clicked": pager}
        n = state["page"]
        return {"headers": PRO_HEADERS, "rows": rows[(n - 1) * 10:n * 10], "total": total,
                "hasNext": pager and n * 10 < len(rows)}
    return evaluate


def test_proradius_walks_the_pages_and_reads_the_plan_list(monkeypatch):
    rows = [_pro_row(f"u{i}") for i in range(25)] + [_pro_row("off", "chip bg-danger")]
    tables = [{"headers": ["Name", "Price"], "rows": [["10M", "$17"], ["20M", "0"], ["", "$1"]]}]
    ok, result = _run(monkeypatch, _provider("proradius"), _proradius(rows, tables=tables))
    assert ok and result["complete"] and len(result["subscribers"]) == 26
    assert result["subscribers"][-1]["status"] == "offline"
    assert result["cost_column"] is None and result["prices"] == {"10M": [17.0, "USD"]}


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
