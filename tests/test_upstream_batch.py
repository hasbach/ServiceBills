"""Batch lifecycle checks with mocked Playwright; no portal access."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import upstream_portal
import upstream_portal_krypton


@pytest.mark.parametrize("adapter", [upstream_portal, upstream_portal_krypton])
def test_batch_one_browser_login_and_fresh_list(adapter, monkeypatch):
    provider = SimpleNamespace(id=1, portal_url="https://example.test",
                               portal_username="u", portal_password="p")
    playwright = MagicMock()
    browser = playwright.chromium.launch.return_value
    page = browser.new_page.return_value
    page.is_closed.return_value = False
    page.locator.return_value.count.return_value = 0
    context = MagicMock()
    context.__enter__.return_value = playwright
    monkeypatch.setattr(adapter, "sync_playwright", lambda: context)
    login = MagicMock()
    monkeypatch.setattr(adapter, "_login", login)
    fresh = MagicMock()
    if adapter is upstream_portal:
        monkeypatch.setattr(adapter, "_goto_subscriber_list", fresh)
    else:
        page.reload = fresh
        monkeypatch.setattr(adapter, "_resolve_column_indices",
                            lambda page: {"Username": 0, "Status": 1, "Expiry Date": 2})
    usernames = ["bach033", "bach03", "missing", "broken", "last"]
    seen = []

    def find(page, username, *args):
        # Navigation must happen even following a not_found/timeout.
        assert fresh.call_count == len(seen) + 1
        seen.append(username)
        if username == "missing":
            raise adapter.SubscriberNotFound(username)
        if username == "broken":
            raise adapter.PlaywrightTimeoutError("slow table")
        return username

    monkeypatch.setattr(adapter, "_find_subscriber_row", find)
    monkeypatch.setattr(adapter, "_parse_status", lambda *args: "offline")
    monkeypatch.setattr(adapter, "_parse_expiry", lambda *args: None)
    results = adapter.get_subscriber_statuses(provider, usernames)
    assert seen == usernames
    assert results == {
        name: ((False, "not_found") if name == "missing" else
               (False, "timeout") if name == "broken" else
               (True, {"status": "offline", "expiry": None}))
        for name in usernames
    }
    playwright.chromium.launch.assert_called_once_with(headless=True)
    login.assert_called_once_with(page, provider)
    browser.close.assert_called_once()


@pytest.mark.parametrize("adapter", [upstream_portal, upstream_portal_krypton])
@pytest.mark.parametrize("expired", ["login", "closed"])
def test_batch_reauthenticates_once(adapter, expired, monkeypatch):
    provider = SimpleNamespace(id=1, portal_url="url", portal_username="u", portal_password="p")
    context = MagicMock()
    browser = context.__enter__.return_value.chromium.launch.return_value
    page = browser.new_page.return_value
    page.is_closed.return_value = False
    monkeypatch.setattr(adapter, "sync_playwright", lambda: context)
    login = MagicMock()
    monkeypatch.setattr(adapter, "_login", login)
    calls = []

    def read(page, provider, username):
        calls.append(username)
        if len(calls) == 2:
            if expired == "closed":
                page.is_closed.return_value = True
                # The replacement page returned by new_page is open.
                replacement = MagicMock()
                replacement.is_closed.return_value = False
                browser.new_page.return_value = replacement
            raise adapter.LoginFailed("expired")
        return {"status": "online", "expiry": None}

    monkeypatch.setattr(adapter, "_read_batch_subscriber", read)
    results = adapter.get_subscriber_statuses(provider, ["first", "second", "third"])
    assert all(ok for ok, value in results.values())
    assert calls == ["first", "second", "second", "third"]
    assert login.call_count == 2
    assert browser.new_page.call_count == (2 if expired == "closed" else 1)


@pytest.mark.parametrize("adapter", [upstream_portal, upstream_portal_krypton])
def test_batch_failed_login_marks_every_username_and_closes_browser(adapter, monkeypatch):
    provider = SimpleNamespace(id=1, portal_url="url", portal_username="u", portal_password="p")
    context = MagicMock()
    browser = context.__enter__.return_value.chromium.launch.return_value
    browser.new_page.return_value.is_closed.return_value = False
    monkeypatch.setattr(adapter, "sync_playwright", lambda: context)
    login = MagicMock(side_effect=adapter.LoginFailed("bad credentials"))
    monkeypatch.setattr(adapter, "_login", login)
    assert adapter.get_subscriber_statuses(provider, ["a", "b"]) == {
        "a": (False, "auth_failed"), "b": (False, "auth_failed")}
    assert login.call_count == 2
    browser.close.assert_called_once()


def test_auto_sync_releases_slot_and_transaction_between_chunks(app, client, monkeypatch):
    from sqlalchemy import event
    import app as appmod
    from tests.conftest import make_tenant
    from tests.test_phase3_network_automation import _enable_automation, _setup_bridged_customer

    headers = make_tenant(client, "Batch tenant", "batch_admin")
    customer_id = _setup_bridged_customer(client, headers)
    second_id = _setup_bridged_customer(client, headers, upstream_username="cust2", name="Second")
    monkeypatch.setattr(appmod, "_UPSTREAM_AUTO_SYNC_BATCH_SIZE", 1)
    with app.app_context():
        first = appmod.db.session.get(appmod.Customer, customer_id)
        second = appmod.db.session.get(appmod.Customer, second_id)
        second.upstream_provider_id = first.upstream_provider_id
        tenant_id = first.tenant_id
        appmod.db.session.commit()
        _enable_automation(app, tenant_id)
        events = []

        class Slot:
            def acquire(self):
                events.append("acquire")
                return True

            def release(self):
                events.append("release")

        monkeypatch.setattr(appmod, "_upstream_sync_semaphore", Slot())

        def scrape(provider, usernames):
            assert not appmod.db.session().in_transaction()
            assert isinstance(provider, SimpleNamespace)
            events.append("scrape")
            return {name: (True, {"status": "online", "expiry": None}) for name in usernames}

        monkeypatch.setattr(appmod.upstream_portal, "get_subscriber_statuses", scrape)
        provider_queries = []

        def track_provider_queries(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("SELECT") and "FROM upstream_provider" in statement:
                provider_queries.append(statement)

        event.listen(appmod.db.engine, "before_cursor_execute", track_provider_queries)
        try:
            appmod.auto_sync_upstream_status_for_tenant(tenant_id)
        finally:
            event.remove(appmod.db.engine, "before_cursor_execute", track_provider_queries)
        assert len(provider_queries) == 1
        assert events == ["acquire", "scrape", "release"] * 2
        assert not appmod.db.session().in_transaction()
        for cid in (customer_id, second_id):
            customer = appmod.db.session.get(appmod.Customer, cid)
            assert customer.upstream_last_status == "online"
            assert customer.upstream_last_synced_at is not None
