"""Index payment windows, network jobs, ticket logs, and reseller lookups."""

import time
import warnings

from alembic import op
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError


revision = 'edc1039d26ff'
down_revision = '7ee801556f9a'
branch_labels = None
depends_on = None


_INDEXES = (
    ('ix_payment_tenant_date', 'payment', ['tenant_id', 'date']),
    ('ix_payment_tenant_paid_or_billed', 'payment', [
        'tenant_id', sa.func.coalesce(sa.column('paid_at'), sa.column('date')),
    ]),
    ('ix_payment_tenant_received', 'payment', [
        'tenant_id', sa.func.coalesce(sa.column('collected_at'), sa.column('paid_at')),
    ]),
    ('ix_network_agent_job_device_op', 'network_agent_job', [
        'device_id', 'operation', 'status', 'created_at',
    ]),
    ('ix_ticket_log_ticket_id', 'ticket_log', ['ticket_id']),
    ('ix_customer_reseller_id', 'customer', ['reseller_id']),
)


def _existing_index_names(bind, table):
    inspector = sa.inspect(bind)
    if bind.dialect.name == 'sqlite':
        # SQLAlchemy skips expression indexes during SQLite reflection.
        with warnings.catch_warnings():
            warnings.filterwarnings(
                'ignore', message='Skipped unsupported reflection of expression-based index',
                category=sa.exc.SAWarning,
            )
            names = {index['name'] for index in inspector.get_indexes(table)}
        names.update(bind.execute(sa.text(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = :table"
        ), {'table': table}).scalars())
        return names
    return {index['name'] for index in inspector.get_indexes(table)}


def _with_lock_retry(bind, ddl, attempts=60):
    # Match the short lock timeout and savepoint retry in e51992e09bc3.
    for attempt in range(attempts):
        try:
            with bind.begin_nested():
                bind.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
                ddl()
                bind.execute(sa.text("SET LOCAL lock_timeout = 0"))
            return
        except OperationalError as exc:
            if 'lock timeout' not in str(exc).lower() or attempt == attempts - 1:
                raise
            time.sleep(2)


def _create_index_if_safe(bind, index_name, table, columns):
    if index_name in _existing_index_names(bind, table):
        print(f"NOTE: {index_name} on {table} already exists, skipping create.")
        return

    if bind.dialect.name == 'postgresql':
        _with_lock_retry(bind, lambda: op.create_index(index_name, table, columns))
    else:
        op.create_index(index_name, table, columns)


def upgrade():
    bind = op.get_bind()
    for index_name, table, columns in _INDEXES:
        _create_index_if_safe(bind, index_name, table, columns)


def downgrade():
    bind = op.get_bind()
    for index_name, table, _ in reversed(_INDEXES):
        if index_name not in _existing_index_names(bind, table):
            continue
        if bind.dialect.name == 'postgresql':
            _with_lock_retry(bind, lambda: op.drop_index(index_name, table_name=table))
        else:
            op.drop_index(index_name, table_name=table)
