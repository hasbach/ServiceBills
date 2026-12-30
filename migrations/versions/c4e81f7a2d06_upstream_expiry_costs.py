"""upstream lists read from the portals, and plan links

Revision ID: c4e81f7a2d06
Revises: a9d4c17e52b8
Create Date: 2026-12-30

Three new tables, nothing existing is touched: what each upstream portal listed
on its last good read (upstream_read, upstream_subscriber) and which upstream
plan a ServiceBills plan is sold on (upstream_plan_link). All start empty.
"""
from alembic import op
import sqlalchemy as sa


revision = 'c4e81f7a2d06'
down_revision = 'a9d4c17e52b8'
branch_labels = None
depends_on = None


def _tables():
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade():
    have = _tables()
    if 'upstream_read' not in have:
        op.create_table(
            'upstream_read',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('tenant_id', sa.Integer(), sa.ForeignKey('tenant.id'), nullable=False),
            sa.Column('upstream_provider_id', sa.Integer(), sa.ForeignKey('upstream_provider.id'),
                      nullable=False, unique=True),
            sa.Column('status', sa.String(length=10), nullable=False),
            sa.Column('started_at', sa.DateTime(), nullable=True),
            sa.Column('read_at', sa.DateTime(), nullable=True),
            sa.Column('last_error', sa.String(length=30), nullable=True),
            sa.Column('complete', sa.Boolean(), nullable=False),
            sa.Column('headers', sa.JSON(), nullable=True),
            sa.Column('prices', sa.JSON(), nullable=True),
            sa.Column('plan_column', sa.String(length=100), nullable=True),
            sa.Column('cost_column', sa.String(length=100), nullable=True),
            sa.Column('plan_column_used', sa.String(length=100), nullable=True),
            sa.Column('cost_column_used', sa.String(length=100), nullable=True))
        op.create_index('ix_upstream_read_tenant_id', 'upstream_read', ['tenant_id'])
    if 'upstream_subscriber' not in have:
        op.create_table(
            'upstream_subscriber',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('tenant_id', sa.Integer(), sa.ForeignKey('tenant.id'), nullable=False),
            sa.Column('upstream_provider_id', sa.Integer(), sa.ForeignKey('upstream_provider.id'), nullable=False),
            sa.Column('username', sa.String(length=150), nullable=False),
            sa.Column('plan_name', sa.String(length=200), nullable=True),
            sa.Column('status', sa.String(length=20), nullable=True),
            sa.Column('expiry', sa.DateTime(), nullable=True),
            sa.Column('cost', sa.Numeric(18, 4), nullable=True),
            sa.Column('currency', sa.String(length=3), nullable=True),
            sa.UniqueConstraint('upstream_provider_id', 'username', name='uq_upstream_subscriber'))
        op.create_index('ix_upstream_subscriber_tenant_id', 'upstream_subscriber', ['tenant_id'])
    if 'upstream_plan_link' not in have:
        op.create_table(
            'upstream_plan_link',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('tenant_id', sa.Integer(), sa.ForeignKey('tenant.id'), nullable=False),
            sa.Column('upstream_provider_id', sa.Integer(), sa.ForeignKey('upstream_provider.id'), nullable=False),
            sa.Column('subscription_plan_id', sa.Integer(), sa.ForeignKey('subscription_plan.id'), nullable=False),
            sa.Column('upstream_plan_name', sa.String(length=200), nullable=False),
            sa.UniqueConstraint('upstream_provider_id', 'subscription_plan_id', name='uq_upstream_plan_link'))
        op.create_index('ix_upstream_plan_link_tenant_id', 'upstream_plan_link', ['tenant_id'])
        op.create_index('ix_upstream_plan_link_subscription_plan_id', 'upstream_plan_link', ['subscription_plan_id'])


def downgrade():
    have = _tables()
    for table in ('upstream_plan_link', 'upstream_subscriber', 'upstream_read'):
        if table in have:
            op.drop_table(table)
