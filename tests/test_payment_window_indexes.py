"""Payment date boundaries and drift-safe index DDL on SQLite."""
import importlib.util
from datetime import datetime
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

import app as appmod
from tests.test_payment_totals import _setup


def test_collected_date_midnight_and_tenant_scope(client):
    headers = _setup(client, 'window')
    payments = appmod.Payment.query.order_by(appmod.Payment.id).all()
    times = [
        datetime(2026, 9, 1, 23, 59, 59, 999999),
        datetime(2026, 9, 2),
        datetime(2026, 9, 2, 12),
        datetime(2026, 9, 2, 23, 59, 59, 999999),
        datetime(2026, 9, 3),
        None,
    ]
    for payment, collected_at in zip(payments, times):
        payment.collected_at = collected_at
    appmod.db.session.commit()
    expected = [p.id for p in payments if p.collected_at and
                p.collected_at.date() == datetime(2026, 9, 2).date()]
    # A second tenant's matching timestamps must not enter the response/totals.
    _setup(client, 'other_window')
    other = appmod.Payment.query.filter(
        appmod.Payment.tenant_id != payments[0].tenant_id).all()
    for payment in other:
        payment.collected_at = datetime(2026, 9, 2, 12)
    appmod.db.session.commit()
    response = client.get('/api/payments', headers=headers,
                          query_string={'collected_date': '2026-09-02'})
    assert response.status_code == 200
    assert {p['id'] for p in response.get_json()['payments']} == set(expected)
    # Preserve the old filter's handling of the last representable day.
    response = client.get('/api/payments', headers=headers,
                          query_string={'collected_date': '9999-12-31'})
    assert response.status_code == 200
    assert response.get_json()['payments'] == []


def test_sqlite_index_upgrade_drift_and_downgrade(monkeypatch):
    path = Path(__file__).resolve().parents[1] / 'migrations/versions/edc1039d26ff_perf_indexes.py'
    spec = importlib.util.spec_from_file_location('payment_window_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine('sqlite://')
    with engine.begin() as connection:
        metadata = sa.MetaData()
        for table_name, columns in {
            'payment': ['tenant_id', 'date', 'paid_at', 'collected_at'],
            'network_agent_job': ['device_id', 'operation', 'status', 'created_at'],
            'ticket_log': ['ticket_id'],
            'customer': ['reseller_id'],
        }.items():
            sa.Table(table_name, metadata, *(sa.Column(c, sa.Integer) for c in columns))
        metadata.create_all(connection)
        monkeypatch.setattr(migration, 'op', Operations(MigrationContext.configure(connection)))
        # Clean upgrade, then repeated upgrade with all indexes (including
        # SQLite's unreflectable expression indexes) already present.
        migration.upgrade()
        migration.upgrade()
        for name, table, _ in migration._INDEXES:
            assert name in migration._existing_index_names(connection, table)
        for expression, index in [
            ('date', 'ix_payment_tenant_date'),
            ('coalesce(paid_at, date)', 'ix_payment_tenant_paid_or_billed'),
            ('coalesce(collected_at, paid_at)', 'ix_payment_tenant_received'),
        ]:
            plan = connection.execute(sa.text(
                f'EXPLAIN QUERY PLAN SELECT * FROM payment WHERE tenant_id = 1 '
                f'AND {expression} >= 10 AND {expression} < 20'
            )).all()
            assert any(index in row[3] for row in plan)
        migration.downgrade()
        # Production drift: only an expression index exists before upgrading.
        name, table, columns = migration._INDEXES[1]
        migration.op.create_index(name, table, columns)
        migration.upgrade()
        migration.downgrade()
        migration.downgrade()
        for name, table, _ in migration._INDEXES:
            assert name not in migration._existing_index_names(connection, table)
    engine.dispose()
