"""The dashboard's upstream summary and the plan links, over the real API with
the portal read replaced by canned lists."""
from datetime import datetime, timedelta

import pytest

import app as appmod
import upstream_costs
import upstream_list
from tests.conftest import auth_headers, make_tenant

NOW = datetime(2026, 12, 30, 3, 0)  # 5 AM in Beirut
TODAY, TOMORROW, LATER = datetime(2026, 12, 30, 12), datetime(2026, 12, 31, 12), datetime(2027, 1, 20)


def sub(username, expiry=TODAY, plan="10M", cost=None, currency="USD", status="online"):
    return {"username": username, "plan": plan, "expiry": expiry, "status": status,
            "cost": cost, "currency": currency if cost else None}


def listing(*subs, **kw):
    return True, {"subscribers": list(subs), "headers": ["Username", "Service", "Price", "User Price"],
                  "plan_column": "Service", "cost_column": "Price", "prices": {}, "complete": True, **kw}


@pytest.fixture
def biz(app, client, monkeypatch):
    class Biz:
        def __init__(self, name="Biz"):
            self.h = make_tenant(client, name, name.lower() + "_admin")
            self.tid = appmod.User.query.filter_by(username=name.lower() + "_admin").first().tenant_id
            tenant = appmod.db.session.get(appmod.Tenant, self.tid)
            tenant.module_overrides = {"upstream_sync": True}
            appmod.db.session.commit()

        def provider(self, name="Smart", product="krypton", **kw):
            body = {"name": name, "product": product, "portal_url": "https://example.test/login",
                    "portal_username": "me", "portal_password": "pw", **kw}
            return client.post("/api/upstream-providers", headers=self.h, json=body).get_json()["provider"]["id"]

        def plan(self, price=25, cost=0, name="انترنت", currency="USD"):
            p = appmod.SubscriptionPlan(tenant_id=self.tid, name=name, price=price, cost=cost,
                                        billing_cycle="monthly", currency=currency)
            appmod.db.session.add(p)
            appmod.db.session.commit()
            return p.id

        def customer(self, provider, username, plan, expiry=TODAY, **kw):
            c = appmod.Customer(tenant_id=self.tid, name="زبون " + str(username), phone="1", address="a",
                                subscription_plan_id=plan, upstream_provider_id=provider, upstream_username=username,
                                subscription_start_date=datetime(2026, 1, 1), subscription_expiry_date=expiry,
                                is_subscription_active=True, **kw)
            appmod.db.session.add(c)
            appmod.db.session.commit()
            return c.id

        def read(self, provider, result, at=NOW):
            monkeypatch.setattr(upstream_list, "list_subscribers", lambda *a: result)
            assert upstream_costs.claim(appmod, self.tid, provider)
            upstream_costs.read_provider(appmod, self.tid, provider)
            row = appmod.UpstreamRead.query.filter_by(upstream_provider_id=provider).first()
            if row and row.status == "ok":
                row.read_at = at  # the test's clock, for the read and what it wrote on customers
                appmod.Customer.query.filter(appmod.Customer.upstream_provider_id == provider,
                                             appmod.Customer.upstream_last_synced_at.isnot(None)).update(
                    {"upstream_last_synced_at": at}, synchronize_session=False)
                appmod.db.session.commit()

        def summary(self, now=NOW):
            return upstream_costs.build_summary(appmod, self.tid, now)

        def one(self, now=NOW):
            (row,) = self.summary(now)["providers"]
            return row
    return Biz


def test_counts_and_costs_come_from_the_upstream_page(biz):
    b = biz()
    p, plan = b.provider(), b.plan(cost=5)
    b.customer(p, "a", plan, LATER)  # ServiceBills is wrong about the date: the page wins
    b.read(p, listing(sub("a", TODAY, cost=18), sub("b", TODAY, cost=18), sub("c", TOMORROW, cost=25),
                      sub("d", LATER, cost=25), sub("old", datetime(2026, 12, 29), cost=25)))
    row = b.one()
    assert row["users_from"] == "upstream" and row["complete"]
    assert row["today"] == {"users": 2, "cost": 36.0, "from_upstream": 2, "from_servicebills": 0, "without_cost": 0}
    assert (row["tomorrow"]["users"], row["tomorrow"]["cost"]) == (1, 25.0)
    assert (row["both_days"]["users"], row["both_days"]["cost"]) == (3, 61.0)
    assert (row["all_active"]["users"], row["all_active"]["cost"]) == (4, 86.0)
    assert row["not_in_servicebills"] == 3
    # Who they are, soonest first; "old" has expired and "a" is a customer.
    assert [(x["username"], x["expires"]) for x in row["unlinked"]] == [
        ("b", TODAY.date().isoformat()), ("c", TOMORROW.date().isoformat()), ("d", LATER.date().isoformat())]
    assert b.summary()["totals"]["both_days"]["cost"] == 61.0


def test_typed_cost_is_the_fallback_and_unknown_is_never_free(biz):
    b = biz()
    p = b.provider()
    typed, untyped = b.plan(cost=14), b.plan(cost=0)
    b.customer(p, "override", typed, cost_override=11)
    b.customer(p, "typed", typed)
    b.customer(p, "nothing", untyped)
    b.read(p, listing(sub("real", cost=18, plan="Gold"), sub("override"), sub("typed"), sub("nothing"), sub("stranger")))
    today = b.one()["today"]
    assert today == {"users": 5, "cost": 43.0, "from_upstream": 1, "from_servicebills": 2, "without_cost": 2}


def test_price_of_the_same_upstream_plan_beats_the_typed_cost(biz):
    b = biz()
    p, plan = b.provider(), b.plan(cost=14)
    b.customer(p, "a", plan)
    b.read(p, listing(sub("a"), prices={"10m ": [17.0, "USD"]}))
    assert b.one()["today"]["cost"] == 17.0
    # Two prices for one plan: neither is "the" price, so the typed cost is used.
    b.read(p, listing(sub("a"), sub("x", LATER, cost=15), sub("y", LATER, cost=16)))
    assert b.one()["today"]["cost"] == 14.0


def test_proradius_keeps_the_last_price_of_a_plan_not_renewed_yet_this_month(biz):
    b = biz()
    for product, kept in (("proradius", 17.0), ("krypton", 0.0)):
        p = b.provider(name=product, product=product)
        b.read(p, listing(sub("a"), prices={"10M": [17.0, "USD"]}))
        b.read(p, listing(sub("a"), prices={"20M": [25.0, "USD"]}))
        row = next(x for x in b.summary()["providers"] if x["name"] == product)
        assert row["today"]["cost"] == kept


def test_link_gives_real_cost_when_the_page_cannot_be_read(biz, client):
    b = biz()
    p, plan = b.provider(), b.plan(cost=14)
    b.customer(p, "a", plan)
    b.read(p, listing(sub("a", LATER, plan="10M", cost=18)))
    stale = NOW + timedelta(days=3)
    r = appmod.Customer.query.first()
    r.subscription_expiry_date = datetime(2027, 1, 2)
    appmod.db.session.commit()
    assert b.one(stale)["users_from"] == "servicebills"
    assert b.one(stale)["today"] == {"users": 1, "cost": 14.0, "from_upstream": 0, "from_servicebills": 1,
                                     "without_cost": 0}
    assert client.put(f"/api/upstream-providers/{p}/plan-links", headers=b.h,
                      json={"links": [{"plan_id": plan, "upstream_plan_name": "10M"}]}).status_code == 200
    assert b.one(stale)["today"] == {"users": 1, "cost": 18.0, "from_upstream": 1, "from_servicebills": 0,
                                     "without_cost": 0}
    # The link points at a plan the upstream no longer has: back to the typed cost.
    client.put(f"/api/upstream-providers/{p}/plan-links", headers=b.h,
               json={"links": [{"plan_id": plan, "upstream_plan_name": "Old 8M"}]})
    assert b.one(stale)["today"]["cost"] == 14.0
    view = client.get(f"/api/upstream-providers/{p}/plan-links", headers=b.h).get_json()
    assert view["plans"][0]["link_found"] is False and view["plans"][0]["on_other_plan"] == 1


def test_link_prices_a_subscriber_missing_in_servicebills(biz, client):
    b = biz()
    p, plan = b.provider(), b.plan(cost=14)
    b.customer(p, "a", plan, LATER)
    b.read(p, listing(sub("a", LATER), sub("stranger", TODAY)))
    assert b.one()["today"]["without_cost"] == 1
    client.put(f"/api/upstream-providers/{p}/plan-links", headers=b.h,
               json={"links": [{"plan_id": plan, "upstream_plan_name": "10M"}]})
    assert b.one()["today"]["cost"] == 14.0


@pytest.mark.parametrize("reason", ["unreachable", "timeout", "auth_failed", "scrape_failed", "empty_list"])
def test_failed_read_keeps_the_last_good_one_then_falls_back(biz, reason):
    b = biz()
    p, plan = b.provider(), b.plan(cost=14)
    b.customer(p, "a", plan, NOW + timedelta(days=2, hours=9))
    b.read(p, listing(sub("a", TOMORROW, cost=18)))
    b.read(p, (False, reason))
    row = b.one()
    assert (row["error"], row["users_from"], row["tomorrow"]["cost"]) == (reason, "upstream", 18.0)
    row = b.one(NOW + timedelta(days=1, hours=3))
    assert row["users_from"] == "servicebills" and row["read_at"]


def test_never_read_uses_servicebills_customers(biz):
    b = biz()
    p, plan = b.provider(product="manual"), b.plan(cost=14)
    b.customer(p, None, plan, datetime(2026, 12, 31))
    b.customer(p, "off", plan, TODAY)
    c = appmod.Customer.query.filter_by(upstream_username="off").first()
    c.is_subscription_active = False
    appmod.db.session.commit()
    row = b.one()
    assert (row["users_from"], row["can_read"]) == ("servicebills", False)
    assert (row["today"]["users"], row["tomorrow"]["users"], row["tomorrow"]["cost"]) == (0, 1, 14.0)


def test_recent_status_sync_dates_are_used_when_the_list_is_not(biz):
    b = biz()
    p, plan = b.provider(), b.plan(cost=14)
    b.customer(p, "a", plan, LATER, upstream_actual_expiry=TODAY, upstream_last_synced_at=NOW - timedelta(hours=3))
    row = b.one()
    assert (row["users_from"], row["today"]["users"]) == ("status_sync", 1)


def test_partial_list_adds_the_customers_it_missed(biz):
    b = biz()
    p, plan = b.provider(product="proradius"), b.plan(cost=14)
    b.customer(p, "a", plan)
    b.customer(p, "b", plan)
    b.read(p, listing(sub("a", cost=18), complete=False))
    row = b.one()
    assert (row["today"]["users"], row["today"]["cost"], row["complete"]) == (2, 32.0, False)
    b.read(p, listing(sub("a", cost=18)))
    row = b.one()
    assert (row["today"]["users"], row["not_on_upstream"]) == (1, 1)


def test_the_day_changes_at_beirut_midnight(biz):
    b = biz()
    p = b.provider()
    b.read(p, listing(sub("a", datetime(2026, 12, 30, 0, 0), cost=1), sub("b", datetime(2026, 12, 31, 23, 59), cost=2)))
    before, after = datetime(2026, 12, 29, 21, 59), datetime(2026, 12, 29, 22, 0)  # UTC, Beirut is +2
    assert b.summary(before)["today"] == "2026-12-29"
    assert [b.one(before)[k]["users"] for k in ("today", "tomorrow")] == [0, 1]
    assert b.summary(after)["today"] == "2026-12-30"
    assert [b.one(after)[k]["users"] for k in ("today", "tomorrow")] == [1, 1]


def test_other_currency_needs_a_rate(biz):
    b = biz()
    p = b.provider()
    b.read(p, listing(sub("a", cost=18), sub("b", cost=1790000, currency="LBP"), sub("c", cost=9, currency=None)))
    s = b.summary()
    assert s["missing_rates"] == ["LBP"]
    assert s["providers"][0]["today"]["cost"] == 27.0 and s["providers"][0]["today"]["without_cost"] == 1
    appmod.db.session.add(appmod.ExchangeRate(tenant_id=b.tid, from_currency="USD", to_currency="LBP", rate=89500,
                                              effective_at=datetime(2026, 1, 1)))
    appmod.db.session.commit()
    s = b.summary()
    assert s["missing_rates"] == [] and s["providers"][0]["today"]["cost"] == 47.0


def test_one_business_never_sees_another(biz, client):
    a, b = biz("Alpha"), biz("Bravo")
    pa, pb = a.provider(), b.provider()
    plan_a, plan_b = a.plan(cost=14), b.plan(cost=99)
    b.customer(pb, "a", plan_b)
    a.read(pa, listing(sub("a", cost=18)))
    assert [x["id"] for x in b.summary()["providers"]] == [pb]
    got = client.get("/api/upstream-costs", headers=b.h).get_json()
    assert [x["id"] for x in got["providers"]] == [pb]
    assert a.one()["people"][0]["name"] is None  # Bravo's customer "a" is not matched
    assert client.get(f"/api/upstream-providers/{pa}/plan-links", headers=b.h).status_code == 404
    assert client.put(f"/api/upstream-providers/{pa}/plan-links", headers=b.h, json={"links": []}).status_code == 404
    assert client.post("/api/upstream-costs/refresh", headers=b.h, json={"provider_id": pa}).status_code == 404
    r = client.put(f"/api/upstream-providers/{pb}/plan-links", headers=b.h,
                   json={"links": [{"plan_id": plan_a, "upstream_plan_name": "x"}]})
    assert r.status_code == 400 and appmod.UpstreamPlanLink.query.count() == 0


@pytest.mark.parametrize("role,allowed", [("finance", True), ("admin,cashier", True), ("employee", False),
                                          ("collector", False), ("cashier", False)])
def test_roles(biz, client, monkeypatch, role, allowed):
    monkeypatch.setattr(upstream_costs, "spawn_reads", lambda *a: None)
    b = biz()
    p = b.provider()
    h = auth_headers(client, "u2", role=role)
    expected = (200, 200, 200, 202) if allowed else (403,) * 4
    got = (client.get("/api/upstream-costs", headers=h).status_code,
           client.get(f"/api/upstream-providers/{p}/plan-links", headers=h).status_code,
           client.put(f"/api/upstream-providers/{p}/plan-links", headers=h, json={"links": []}).status_code,
           client.post("/api/upstream-costs/refresh", headers=h, json={"provider_id": p}).status_code)
    assert got == expected
    assert client.get("/api/upstream-costs").status_code == 401


def test_module_off_is_403(biz, client):
    b = biz()
    appmod.db.session.get(appmod.Tenant, b.tid).module_overrides = {"upstream_sync": False}
    appmod.db.session.commit()
    assert client.get("/api/upstream-costs", headers=b.h).status_code == 403


def test_refresh_starts_each_provider_once(biz, client, monkeypatch):
    b = biz()
    p, _ = b.provider(), b.provider("Manual", "manual")
    started = []
    monkeypatch.setattr(upstream_costs, "spawn_reads", lambda mod, tid, ids: started.append((tid, ids)))
    post = lambda **body: client.post("/api/upstream-costs/refresh", headers=b.h, json=body).get_json()["started"]
    assert post() == [p]
    assert post() == []  # still running
    assert next(x for x in client.get("/api/upstream-costs", headers=b.h).get_json()["providers"]
                if x["id"] == p)["reading"]
    read = appmod.UpstreamRead.query.one()
    read.started_at = datetime.utcnow() - timedelta(minutes=20)  # the process died
    appmod.db.session.commit()
    assert post(provider_id=p) == [p]
    read = appmod.UpstreamRead.query.one()
    read.status, read.read_at = "ok", datetime.utcnow()
    appmod.db.session.commit()
    assert post() == []  # just read
    assert post(provider_id=p, force=True) == [p]
    assert started == [(b.tid, [p])] * 3


def test_links_suggest_the_plan_customers_really_use(biz, client):
    b = biz()
    p, plan = b.provider(), b.plan(price=25)
    for u in ("a", "b", "c"):
        b.customer(p, u, plan)
    b.read(p, listing(sub("a", plan="10M", cost=18), sub("b", plan="10M", cost=18), sub("c", plan="20M", cost=25)))
    view = client.get(f"/api/upstream-providers/{p}/plan-links", headers=b.h).get_json()
    assert view["plans"][0]["suggestion"] == {"name": "10M", "matched": 2, "of": 3}
    assert [(x["name"], x["users"], x["cost"]) for x in view["upstream_plans"]] == [("10M", 2, 18.0), ("20M", 1, 25.0)]
    url = f"/api/upstream-providers/{p}/plan-links"
    r = client.put(url, headers=b.h, json={"links": [{"plan_id": plan, "upstream_plan_name": "10M"}]}).get_json()
    assert (r["plans"][0]["link"], r["plans"][0]["on_other_plan"], r["read_again"]) == ("10M", 1, False)
    r = client.put(url, headers=b.h, json={"links": [{"plan_id": plan, "upstream_plan_name": None}]}).get_json()
    assert r["plans"][0]["link"] is None
    # Confirming the column in use is free; picking another needs a new read.
    assert client.put(url, headers=b.h, json={"cost_column": "Price"}).get_json()["read_again"] is False
    assert client.put(url, headers=b.h, json={"cost_column": "User Price"}).get_json()["read_again"] is True
    for bad in ({"cost_column": "Nope"}, {"links": "x"}, {"links": [{"plan_id": 999}]}, []):
        assert client.put(url, headers=b.h, json=bad).status_code == 400


def test_changing_the_account_forgets_the_old_list(biz, client):
    b = biz()
    p, plan = b.provider(), b.plan(cost=14)
    b.read(p, listing(sub("a", cost=18)))
    client.put(f"/api/upstream-providers/{p}", headers=b.h, json={"name": "Renamed"})
    assert appmod.UpstreamSubscriber.query.count() == 1
    client.put(f"/api/upstream-providers/{p}", headers=b.h, json={"portal_username": "other"})
    assert appmod.UpstreamSubscriber.query.count() == 0 and appmod.UpstreamRead.query.count() == 0


def test_account_changed_while_reading_drops_the_result(biz, monkeypatch):
    b = biz()
    p = b.provider()

    def slow_read(*a):
        appmod.db.session.get(appmod.UpstreamProvider, p).portal_username = "other"
        appmod.db.session.commit()
        return listing(sub("a", cost=18))
    monkeypatch.setattr(upstream_list, "list_subscribers", slow_read)
    upstream_costs.claim(appmod, b.tid, p)
    upstream_costs.read_provider(appmod, b.tid, p)
    assert appmod.UpstreamSubscriber.query.count() == 0
    assert appmod.UpstreamRead.query.one().last_error == "provider_changed"


def test_a_crash_while_reading_ends_the_run(biz, monkeypatch):
    b = biz()
    p = b.provider()
    monkeypatch.setattr(upstream_list, "list_subscribers", lambda *a: 1 / 0)
    upstream_costs.claim(appmod, b.tid, p)
    upstream_costs.read_provider(appmod, b.tid, p)
    assert appmod.UpstreamRead.query.one().status == "failed"
    assert upstream_costs.claim(appmod, b.tid, p)


def test_daily_job_is_opt_in_and_refreshes_customer_status(biz, client, monkeypatch):
    b = biz()
    p, plan = b.provider(), b.plan()
    cid = b.customer(p, "a", plan)
    monkeypatch.setattr(upstream_list, "list_subscribers", lambda *a: listing(sub("a", TOMORROW, status="offline")))
    upstream_costs.read_lists_for_tenant(appmod, b.tid)
    assert appmod.UpstreamRead.query.count() == 0
    settings = appmod.BusinessSettings.query.filter_by(tenant_id=b.tid).first()
    if settings is None:
        settings = appmod.BusinessSettings(tenant_id=b.tid, business_name="B", address="a", mobile="1")
        appmod.db.session.add(settings)
    settings.upstream_sync_automation_enabled = True
    appmod.db.session.commit()
    upstream_costs.read_lists_for_tenant(appmod, b.tid)
    c = appmod.db.session.get(appmod.Customer, cid)
    assert (c.upstream_last_status, c.upstream_actual_expiry) == ("offline", TOMORROW)
    assert c.upstream_last_synced_at is not None


def test_reports_and_books_are_untouched(biz):
    b = biz()
    p = b.provider()
    b.read(p, listing(sub("a", cost=18)))
    b.summary()
    assert appmod.UpstreamProviderPayment.query.count() == 0
    assert appmod.db.session.get(appmod.UpstreamProvider, p).balance == 0


def test_deleting_a_plan_or_provider_removes_its_links(biz, client):
    b = biz()
    p, plan = b.provider(), b.plan()
    b.read(p, listing(sub("a")))
    client.put(f"/api/upstream-providers/{p}/plan-links", headers=b.h,
               json={"links": [{"plan_id": plan, "upstream_plan_name": "10M"}]})
    assert client.delete(f"/api/subscription_plans/{plan}", headers=b.h).status_code == 200
    assert appmod.UpstreamPlanLink.query.count() == 0
    assert client.delete(f"/api/upstream-providers/{p}", headers=b.h).status_code == 200
    assert appmod.UpstreamRead.query.count() == appmod.UpstreamSubscriber.query.count() == 0
