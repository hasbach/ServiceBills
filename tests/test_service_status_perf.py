from datetime import datetime
from sqlalchemy import event
from app import db, ServiceStatus, Customer
from tests.conftest import make_tenant
from tests.test_daily_cash_report import _make_customer, _make_plan


def test_service_status_single_query(app, client):
    headers = make_tenant(client, "Demo", "demo")
    hidden = make_tenant(client, "Other", "other")
    expected = []
    for hdr, names in ((headers, ("First", "Second", "Third")), (hidden, ("Other",))):
        plan = _make_plan(client, hdr)
        for day, name in enumerate(names, 1):
            cid = _make_customer(client, hdr, plan, name=name)
            c = db.session.get(Customer, cid)
            status = ServiceStatus(tenant_id=c.tenant_id, customer_id=cid, status="active", notes=name, last_updated=datetime(2026, 1, day))
            db.session.add(status)
            db.session.commit()
            if hdr is headers:
                expected.insert(0, dict(id=status.id, customer_name=name, status="active", notes=name, last_updated=f"2026-01-{day:02d} 00:00:00"))
    db.session.remove()
    queries = []

    def collect(conn, cursor, statement, parameters, context, executemany):
        if "from service_status" in statement.lower() or "from customer " in statement.lower().replace("\n", " "):
            queries.append(statement)

    event.listen(db.engine, "before_cursor_execute", collect)
    try:
        response = client.get("/api/service-statuses", headers=headers)
    finally:
        event.remove(db.engine, "before_cursor_execute", collect)
    assert response.status_code == 200
    assert response.get_json() == expected
    assert len(queries) == 1, queries
