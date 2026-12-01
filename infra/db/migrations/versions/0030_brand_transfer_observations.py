"""Persist brand-to-brand transfer observations with lineage and quality metadata.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-01

Task: ODP-BRAND-TRANSFER-IMPLEMENTATION-001
"""

from __future__ import annotations

from pathlib import Path

from alembic import op

revision: str = "0030"
down_revision: str = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    sql = (
        Path(__file__).resolve().parents[1]
        / "000037_brand_transfer_observations.sql"
    ).read_text(encoding="utf-8")
    connection = op.get_bind()
    raw = getattr(connection, "connection", None)
    driver = getattr(raw, "driver_connection", raw)
    if driver is not None and hasattr(driver, "cursor"):
        with driver.cursor() as cursor:
            cursor.execute(sql)
    else:
        op.execute(sql)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS core.brand_transfer_observations")
