from tests.conftest import make_tenant
from tests.test_upstream_status_sync import _setup_bridged_customer


def test_customer_detail_matches_list_entry(client):
    headers = make_tenant(client, "Biz A", "a_admin")
    customer_id = _setup_bridged_customer(client, headers)
    assert customer_id is not None

    listed = client.get("/api/customers", headers=headers)
    assert listed.status_code == 200
    entry = next(c for c in listed.get_json()["customers"] if c["id"] == customer_id)
    assert entry["upstream_provider_name"] == "Terra"

    detail = client.get(f"/api/customers/{customer_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.get_json() == entry


def test_customer_detail_unknown_id(client):
    headers = make_tenant(client, "Biz A", "a_admin")

    response = client.get("/api/customers/999999", headers=headers)
    assert response.status_code == 404
    assert response.get_json() == {"error": "Customer not found"}


def test_customer_detail_other_tenant(client):
    owner_headers = make_tenant(client, "Biz A", "a_admin")
    customer_id = _setup_bridged_customer(client, owner_headers)
    assert customer_id is not None
    other_headers = make_tenant(client, "Biz B", "b_admin")

    response = client.get(f"/api/customers/{customer_id}", headers=other_headers)
    assert response.status_code == 404
    assert response.get_json() == {"error": "Customer not found"}


def test_customer_detail_requires_authentication(client):
    listed = client.get("/api/customers")
    detail = client.get("/api/customers/1")

    assert listed.status_code in (401, 422)
    assert detail.status_code == listed.status_code
