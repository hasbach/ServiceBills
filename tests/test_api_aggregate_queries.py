from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

import app as m
from tests.conftest import make_tenant


DAY = datetime(2026, 6, 15, 12)


@pytest.fixture
def seeded(client):
    headers = make_tenant(client, "Query Shop", "query_admin")
    tenant = m.Tenant.query.filter_by(slug="query-shop").one()
    tenant.module_overrides = {"whish_payments": True, "upstream_sync": True}
    plan = m.SubscriptionPlan(tenant_id=tenant.id, name="Zebra", price=20, cost=5,
                              billing_cycle="monthly")
    m.db.session.add(plan)
    m.db.session.flush()
    ids = tenant.id, plan.id
    m.db.session.commit()
    return headers, *ids


def add_customer(tenant_id, plan_id, name, **fields):
    customer = m.Customer(tenant_id=tenant_id, subscription_plan_id=plan_id, name=name,
                          phone=f"555-{name}", address="Street", subscription_start_date=DAY,
                          subscription_expiry_date=DAY + timedelta(days=30), **fields)
    m.db.session.add(customer)
    m.db.session.flush()
    return customer


def test_dashboard_totals_for_all_time_and_date_range(client, seeded):
    headers, tid, pid = seeded
    debtor = add_customer(tid, pid, "Debtor", balance=-17, is_subscription_active=True)
    add_customer(tid, pid, "Credit", balance=8, is_subscription_active=False)
    supplier = m.Supplier(tenant_id=tid, name="Parts")
    employee = m.Employee(tenant_id=tid, name="Staff")
    m.db.session.add_all([supplier, employee])
    m.db.session.flush()
    category = m.ExpenseCategory.query.filter_by(tenant_id=tid, name="Rent").one()

    def payment(amount, when=DAY, **flags):
        return m.Payment(tenant_id=tid, customer_id=debtor.id, amount=amount,
                         paid=True, date=when, paid_at=when, **flags)

    def expense(amount, when=DAY, **fields):
        return m.Expense(tenant_id=tid, category_id=category.id, amount=amount,
                         date=when, description="Expense", **fields)

    earlier = DAY - timedelta(days=40)
    m.db.session.add_all([
        payment(40), payment(5, is_refund=True), payment(80, is_gratis=True),
        payment(90, settled_from_credit=True), payment(12, earlier),
        expense(3), expense(13, earlier), expense(100, is_credit=True),
        expense(7, employee_id=employee.id),
        m.SupplierPayment(tenant_id=tid, supplier_id=supplier.id, amount=11, payment_date=DAY),
        m.SalaryPayment(tenant_id=tid, employee_id=employee.id, amount=2, payment_date=DAY),
    ])
    m.db.session.commit()

    expected = {
        "totalCustomers": 2, "activeCustomers": 1, "outstandingBalance": -17.0,
        "customerRevenue": 35.0, "resellerRevenue": 0.0, "totalRevenue": 35.0,
        "manualExpenses": 3.0, "supplierExpenses": 11.0, "payrollExpenses": 9.0,
        "upstreamExpenses": 0.0, "totalExpenses": 23.0,
        "subscriptionsBreakdown": [{"plan_name": "Zebra", "count": 1}],
    }
    ranged = client.get("/api/dashboard?start_date=2026-06-01&end_date=2026-06-30", headers=headers)
    assert ranged.status_code == 200
    assert ranged.get_json() == expected
    all_time = client.get("/api/dashboard", headers=headers)
    assert all_time.status_code == 200
    assert all_time.get_json() == dict(expected, customerRevenue=47.0, totalRevenue=47.0,
                                       manualExpenses=16.0, totalExpenses=36.0)


def get_with_selects(client, headers, url):
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(" ".join(statement.lower().split()))

    engine = m.db.engine
    # Release seeded entities so lazy loads cannot be hidden by the identity map.
    m.db.session.remove()
    event.listen(engine, "before_cursor_execute", record)
    try:
        response = client.get(url, headers=headers)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert response.status_code == 200, response.get_json()
    return response.get_json(), statements


def test_customer_update_recalculates_only_when_estimate_values_change(client, seeded, monkeypatch):
    headers, tid, pid = seeded
    cid = add_customer(tid, pid, "Owner", discount=3).id
    m.db.session.commit()
    recalculations = []
    monkeypatch.setattr(m, "recalculate_estimated_profit", recalculations.append)

    url = f"/api/customers/{cid}"
    reply = client.put(url, headers=headers, json={"notes": "Call after noon"})
    assert reply.status_code == 200
    assert reply.get_json()["customer"]["notes"] == "Call after noon"
    assert client.put(url, headers=headers, json={"discount": "3"}).status_code == 200
    assert recalculations == []
    # Reseller lookup flushes the changed discount before the final commit.
    reseller = m.Reseller(tenant_id=tid, name="Partner", phone="123", type="type1")
    m.db.session.add(reseller)
    m.db.session.commit()
    assert client.put(url, headers=headers, json={"discount": 4, "reseller_id": reseller.id}).status_code == 200
    assert recalculations == [tid]


def test_by_plan_groups_labels_and_preserves_first_appearance(client, seeded):
    headers, tid, pid = seeded
    duplicate = m.SubscriptionPlan(tenant_id=tid, name="Zebra", price=20, billing_cycle="yearly")
    different = m.SubscriptionPlan(tenant_id=tid, name="Alpha", price=10, billing_cycle="monthly")
    m.db.session.add_all([duplicate, different])
    m.db.session.flush()
    add_customer(tid, pid, "First", is_subscription_active=True)
    add_customer(tid, 999999, "Missing", is_subscription_active=True)
    add_customer(tid, different.id, "Second", is_subscription_active=True)
    add_customer(tid, duplicate.id, "Duplicate", is_subscription_active=True)
    add_customer(tid, pid, "Inactive", is_subscription_active=False)
    m.db.session.commit()
    zebra_label = f"Zebra - ${duplicate.price}"
    alpha_label = f"Alpha - ${different.price}"

    result, queries = get_with_selects(client, headers, "/api/reports/active-subscriptions-by-plan")
    assert result == [
        {"plan_name": zebra_label, "active_count": 2},
        {"plan_name": "No Plan - $0", "active_count": 1},
        {"plan_name": alpha_label, "active_count": 1},
    ]
    customer_queries = [sql for sql in queries if " from customer " in sql]
    assert len(customer_queries) == 1
    assert "group by" in customer_queries[0] and "count(customer.id)" in customer_queries[0]


@pytest.mark.parametrize(("model", "foreign_key", "url"), [
    (m.Reseller, "reseller_id", "/api/resellers"),
    (m.UpstreamProvider, "upstream_provider_id", "/api/upstream-providers"),
])
def test_parent_lists_fetch_customer_ids_in_one_query(client, seeded, model, foreign_key, url):
    headers, tid, pid = seeded
    empty, queries = get_with_selects(client, headers, url)
    assert empty == []
    assert not any(" from customer " in sql for sql in queries)

    other = m.Tenant(name="Other", slug="other")
    m.db.session.add(other)
    m.db.session.flush()
    extra = {"phone": "123", "type": "type1"} if model is m.Reseller else {}
    parents = [model(tenant_id=tid, name=name, **extra) for name in ("A", "B", "C")]
    foreign_parent = model(tenant_id=other.id, name="Foreign", **extra)
    m.db.session.add_all([*parents, foreign_parent])
    m.db.session.flush()
    expected = [dict(parent.to_dict(), customers=[]) for parent in parents]
    for index, parent in enumerate([parents[0], parents[1], parents[0], foreign_parent]):
        cid = add_customer(tid, pid, str(index), **{foreign_key: parent.id}).id
        if parent is not foreign_parent:
            expected[parents.index(parent)]["customers"].append(cid)
    m.db.session.commit()

    result, queries = get_with_selects(client, headers, url)
    assert result == expected
    customer_queries = [sql for sql in queries if " from customer " in sql]
    assert len(customer_queries) == 1
    assert customer_queries[0].startswith(f"select customer.{foreign_key} as ")
    assert "customer.name" not in customer_queries[0]


def test_whish_report_reuses_the_joined_customers(client, seeded):
    headers, tid, pid = seeded
    expected = []
    for index in range(3):
        customer = add_customer(tid, pid, str(index))
        payment = m.Payment(tenant_id=tid, customer_id=customer.id, amount=20)
        m.db.session.add(payment)
        m.db.session.flush()
        link = m.CustomerPaymentLink(
            tenant_id=tid, customer_id=customer.id, payment_id=payment.id, amount=20, currency="USD",
            view_token=f"view-{index}", callback_token=f"callback-{index}", status="pending",
            created_at=DAY + timedelta(hours=index), expires_at=DAY + timedelta(days=1),
        )
        m.db.session.add(link)
        m.db.session.flush()
        expected.append(dict(link.to_dict(), customer_name=customer.name,
                             customer_phone=customer.phone, source="payment_link"))
    m.db.session.commit()

    result, queries = get_with_selects(client, headers, "/api/reports/customer-whish-payments?status=pending")
    assert result["links"] == expected[::-1]
    assert len([sql for sql in queries if " from customer_payment_link " in sql]) == 1
    assert not any(" from customer " in sql for sql in queries)


def test_ticket_page_batches_customers_and_preserves_logs(client, seeded):
    headers, tid, pid = seeded
    user = m.User.query.filter_by(username="query_admin").one()
    expected = []
    for index in range(4):
        customer = add_customer(tid, pid, str(index))
        stamp = DAY + timedelta(hours=index)
        ticket = m.SupportTicket(
            tenant_id=tid, customer_id=customer.id, title=f"Ticket {index}", description="Details",
            priority="medium", status="resolved", created_at=stamp, updated_at=stamp,
            in_progress_by_id=user.id, resolved_by_id=user.id, in_progress_at=stamp, resolved_at=stamp,
        )
        m.db.session.add(ticket)
        m.db.session.flush()
        logs = []
        for action, timestamp in [("resolved", stamp), ("created", DAY)]:
            log = m.TicketLog(tenant_id=tid, ticket_id=ticket.id, user_id=user.id,
                              action=action, timestamp=timestamp)
            m.db.session.add(log)
            m.db.session.flush()
            logs.append({"id": log.id, "username": user.username, "action": action,
                         "timestamp": timestamp.strftime("%Y-%m-%d %H:%M:%S"), "details": None})
        stamp = stamp.strftime("%Y-%m-%d %H:%M:%S")
        expected.append({
            "id": ticket.id, "customer_id": customer.id, "customer_name": customer.name,
            "title": ticket.title, "description": "Details", "priority": "medium", "status": "resolved",
            "created_at": stamp, "updated_at": stamp, "in_progress_at": stamp, "resolved_at": stamp,
            "in_progress_by": user.username, "resolved_by": user.username,
            "logs": sorted(logs, key=lambda row: row["timestamp"]),
        })
    m.db.session.commit()

    for per_page in (1, 3):
        result, queries = get_with_selects(
            client, headers, f"/api/support-tickets?per_page={per_page}",
        )
        assert result["total"] == 4
        assert result["pages"] == (4 + per_page - 1) // per_page
        assert result["current_page"] == 1
        assert result["tickets"] == expected[::-1][:per_page]
        assert len([sql for sql in queries if " from customer " in sql]) == 1
        assert len([sql for sql in queries if " from support_ticket " in sql]) == 2
