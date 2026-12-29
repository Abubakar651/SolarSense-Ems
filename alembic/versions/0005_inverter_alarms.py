"""Persisted GoodWe SEMS+ alarm & grid-loss fault history per site.

Revision ID: 0005_inverter_alarms
Revises: 0004_meter_totals
Create Date: 2026-12-29

Adds `inverter_alarms` with composite PK (site_id, warning_id) and index on (site_id, started_at)
for fast outage history and alert lookbacks. Enables Row Level Security on PostgreSQL so tables
stay default-deny if Supabase Data API is ever enabled later.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_inverter_alarms"
down_revision = "0004_meter_totals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inverter_alarms",
        sa.Column("site_id", sa.Uuid(), sa.ForeignKey("sites.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("warning_id", sa.String(length=64), primary_key=True),
        sa.Column("warning_code", sa.String(length=64), nullable=False),
        sa.Column("alarm_name", sa.String(length=160), nullable=False),
        sa.Column("severity", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_minutes", sa.Float(), nullable=False),
        sa.Column("is_grid_loss", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.CheckConstraint("status IN ('Active', 'Recovered')", name="ck_inverter_alarms_status"),
    )
    op.create_index("ix_inverter_alarms_site_started", "inverter_alarms", ["site_id", "started_at"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute('ALTER TABLE "inverter_alarms" ENABLE ROW LEVEL SECURITY')


def downgrade() -> None:
    op.drop_index("ix_inverter_alarms_site_started", table_name="inverter_alarms")
    op.drop_table("inverter_alarms")
