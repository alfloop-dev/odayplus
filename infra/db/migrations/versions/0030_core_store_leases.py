"""Add core.store_leases and expansion.candidate_site_lease_terms tables.

Revision ID: 0030
Revises: 0029
Task: ODP-NET002-LEASE-IMPLEMENTATION-001
"""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision: str = "0030"
down_revision: str = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    sql = (
        Path(__file__).resolve().parents[1] / "000037_core_store_leases.sql"
    ).read_text(encoding="utf-8")
    connection = op.get_bind()
    raw = getattr(connection, "connection", None)
    driver = getattr(raw, "driver_connection", raw)
    if driver is not None and hasattr(driver, "cursor"):
        with driver.cursor() as cursor:
            cursor.execute(sql)
    else:
        op.execute(sa.text(sql))


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS expansion.candidate_site_lease_terms CASCADE"))
    op.execute(sa.text("DROP TABLE IF EXISTS core.store_leases CASCADE"))
