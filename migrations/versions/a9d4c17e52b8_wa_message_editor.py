"""message templates editor: reseller template names, wording awaiting approval

Revision ID: a9d4c17e52b8
Revises: edc1039d26ff
Create Date: 2026-12-28

Additive only. The four reseller template names were fixed in the code; NULL
keeps those same names. activate_when_approved marks a new wording that
replaces the template in use once Meta approves it (wa_messages.py), so no
existing template is affected.
"""
import time

from alembic import op
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError


revision = 'a9d4c17e52b8'
down_revision = 'edc1039d26ff'
branch_labels = None
depends_on = None


_COLUMNS = (
    ('whats_app_settings', 'template_reseller_credit_added', 'VARCHAR(200)', sa.String(length=200)),
    ('whats_app_settings', 'template_reseller_discount_applied', 'VARCHAR(200)', sa.String(length=200)),
    ('whats_app_settings', 'template_reseller_customer_renewed', 'VARCHAR(200)', sa.String(length=200)),
    ('whats_app_settings', 'template_reseller_payment_collected', 'VARCHAR(200)', sa.String(length=200)),
    ('whats_app_template', 'activate_when_approved', 'BOOLEAN NOT NULL DEFAULT false', sa.Boolean()),
)


def _with_lock_retry(bind, ddl, attempts=60):
    """Both tables are read on every send, so don't queue behind the live app:
    short lock_timeout inside a savepoint, as in 6bf7151ee83f."""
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


def _existing(bind, table):
    return {c['name'] for c in sa.inspect(bind).get_columns(table)}


def upgrade():
    bind = op.get_bind()
    for table, name, pg_type, sa_type in _COLUMNS:
        if name in _existing(bind, table):
            continue
        if bind.dialect.name == 'postgresql':
            _with_lock_retry(bind, lambda: bind.execute(sa.text(
                'ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} {}'.format(table, name, pg_type))))
        else:
            required = isinstance(sa_type, sa.Boolean)
            with op.batch_alter_table(table) as batch:
                batch.add_column(sa.Column(name, sa_type, nullable=not required,
                                           server_default=sa.false() if required else None))


def downgrade():
    bind = op.get_bind()
    for table, name, _, _ in reversed(_COLUMNS):
        if name in _existing(bind, table):
            with op.batch_alter_table(table) as batch:
                batch.drop_column(name)
