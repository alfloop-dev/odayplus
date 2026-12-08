"""Apply the store opening authority lineage ledger (000010).

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-08

Task: ODP-STORE-OPENING-LINEAGE-MIGRATION-261208

``000010_store_opening_authority_lineage.sql`` was never referenced by a
revision, so ``intake.store_opening_authority_lineage`` existed in no
environment. The ledger references intake tables from the separately ordered
assisted intake stack; the SQL skips a wholly absent intake context and rejects
a partial one (see the file header for the required order).
"""

from __future__ import annotations

from pathlib import Path

from alembic import op

revision: str = "0033"
down_revision: str = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    sql = (
        Path(__file__).resolve().parents[1]
        / "000010_store_opening_authority_lineage.sql"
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
    op.execute("DROP TABLE IF EXISTS intake.store_opening_authority_lineage")
    op.execute("DROP INDEX IF EXISTS core.idx_stores_tenant_opened_on")
