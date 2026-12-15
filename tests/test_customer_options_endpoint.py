from datetime import datetime

from app import Customer, SubscriptionPlan, User, db
from tests.conftest import auth_headers, make_tenant


def test_customer_options_are_slim_ordered_unpaginated_and_tenant_scoped(client):
    make_tenant(client, "Biz A", "a_admin")
    headers = auth_headers(client, username="a_employee", role="employee")
    other_headers = make_tenant(client, "Biz B", "b_admin")

    for username, names in [
        ("a_admin", ["Zoe", "Ada", "Ada"] + [f"Customer {i:04d}" for i in range(997)]),
        ("b_admin", ["Other tenant"]),
    ]:
        tenant_id = User.query.filter_by(username=username).one().tenant_id
        plan = SubscriptionPlan(tenant_id=tenant_id, name="Basic", price=10, billing_cycle="monthly")
        db.session.add(plan)
        db.session.flush()
        db.session.add_all(
            Customer(
                tenant_id=tenant_id,
                name=name,
                phone=f"7000{i:04d}",
                address="Main Street",
                subscription_plan_id=plan.id,
                subscription_expiry_date=datetime(2024, 1, 1),
                is_subscription_active=i % 2 == 0,
            )
            for i, name in enumerate(names)
        )
    db.session.commit()

    listed = client.get("/api/customers?status=all&per_page=1100", headers=headers)
    assert listed.status_code == 200
    expected = [
        {field: customer[field] for field in ("id", "name", "phone")}
        for customer in listed.get_json()["customers"]
    ]
    assert len(expected) == 1000

    response = client.get("/api/customers/options", headers=headers)
    assert response.status_code == 200
    assert response.get_json() == sorted(expected, key=lambda customer: (customer["name"], customer["id"]))

    other = client.get("/api/customers/options", headers=other_headers).get_json()
    assert [customer["name"] for customer in other] == ["Other tenant"]


def test_customer_options_requires_authentication(client):
    assert client.get("/api/customers/options").status_code == 401
