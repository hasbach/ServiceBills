import os
import sys
os.environ["DATABASE_PATH"] = ":memory:"
os.environ["JWT_SECRET_KEY"] = "test-secret-not-for-prod"
import pytest
from app import app as flask_app, db, User, Tenant
import vsol_olt


@pytest.fixture(autouse=True)
def _reset_onu_inventory(monkeypatch):
    """Recreated databases can reuse the same tenant and OLT IDs across tests."""
    monkeypatch.setattr("app._onu_inventory", vsol_olt.OnuInventoryCache())
    agent = sys.modules.get("servicebills_agent")
    if agent is not None:
        monkeypatch.setattr(agent, "_onu_inventory", vsol_olt.OnuInventoryCache())


def pytest_configure(config):
    config.addinivalue_line("markers", "postgres: requires a PostgreSQL test database")


@pytest.fixture
def app():
    flask_app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI="sqlite:///:memory:")
    with flask_app.app_context():
        db.create_all()
        # Currency is a small reference table normally seeded by its Alembic
        # migration (see migrations/versions/*_add_currency_and_exchange_rate.py);
        # tests build schema via create_all(), not migrations, so seed it here too.
        from app import Currency
        db.session.add(Currency(code='USD', name='US Dollar', decimal_places=2))
        db.session.add(Currency(code='LBP', name='Lebanese Pound', decimal_places=0))
        db.session.commit()
        yield flask_app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


def auth_headers(client, username="admin", password="pw", role="admin"):
    """Register (or re-authenticate) `username` and return its bearer headers.

    role="admin" (the default) goes through the public /api/register flow,
    exactly as before -- which always provisions a brand-new tenant with this
    user as its admin, or (if `username` already exists, e.g. a prior
    make_tenant() call) just re-logs into that existing account.

    Any other role has no public self-serve path: /api/register hardcodes
    role='admin', and POST /api/users (which does accept a role) requires an
    admin's own bearer token to call. Callers that pass role= want a second,
    differently-privileged user inside the tenant a preceding make_tenant()/
    auth_headers() call in the same test already created -- not yet another
    isolated tenant -- so build that row directly against the most recently
    created tenant instead of round-tripping through an admin-authenticated
    request.
    """
    if role == "admin":
        client.post("/api/register", json={"username": username, "password": password})
    else:
        tenant = Tenant.query.order_by(Tenant.id.desc()).first()
        if tenant is None:
            # Fail here, at the actual mistake, instead of building a
            # tenant-less user that later 401s from deep inside
            # current_tenant_id() with no clue why. auth_headers(role=...)
            # attaches the new user to the most recently created tenant, so
            # a preceding make_tenant(...) call (or a role="admin"
            # auth_headers(...) call) is required in the same test.
            raise RuntimeError(
                "auth_headers(role={!r}) requires a tenant to already exist "
                "-- call make_tenant(...) first.".format(role))
        user = User(username=username, role=role, tenant_id=tenant.id)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
    r = client.post("/api/login", json={"username": username, "password": password})
    token = r.get_json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def make_tenant(client, business_name, username, password="pw"):
    """Register a new tenant (business) and return auth headers for its admin user."""
    client.post("/api/register", json={"username": username, "password": password,
                                       "business_name": business_name})
    r = client.post("/api/login", json={"username": username, "password": password})
    return {"Authorization": f"Bearer {r.get_json()['access_token']}"}


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """The limiter keeps in-memory counters process-wide; parametrised tests
    hitting the public license endpoints would otherwise trip 429s."""
    from app import limiter
    limiter.reset()
    yield
