"""Smart-meter cumulative export/import totals on inverter_samples for midnight-baseline daily grid energy.

Revision ID: 0004_meter_totals
Revises: 0003_panel_washes
Create Date: 2026-12-15
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_meter_totals"
down_revision = "0003_panel_washes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("inverter_samples") as batch:
        batch.add_column(sa.Column("meter_total_export_kwh", sa.Float(), nullable=True))
        batch.add_column(sa.Column("meter_total_import_kwh", sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("inverter_samples") as batch:
        batch.drop_column("meter_total_import_kwh")
        batch.drop_column("meter_total_export_kwh")
