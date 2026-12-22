"""Version four-light operational event policies through the existing seed.

Revision ID: 0034
Revises: 0033
Task: ODP-FOUR-OPS-DIMENSIONS-261221
"""

from __future__ import annotations

from pathlib import Path

from alembic import op

revision: str = "0034"
down_revision: str = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    sql = (
        Path(__file__).resolve().parents[1]
        / "000040_forecast_operational_dimensions.sql"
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
    # Expand-only: decisions may already cite v2. Never erase their policy or
    # silently reopen v1; a rollback is a separate governed policy version.
    op.execute("SELECT 1")
