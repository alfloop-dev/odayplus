"""Declare the decided freshness periods of already registered Intake sources."""

from pathlib import Path

from alembic import op

revision: str = "0036"
down_revision: str = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    sql = (
        Path(__file__).resolve().parents[1] / "000042_intake_source_freshness_policy.sql"
    ).read_text()
    connection = op.get_bind()
    raw = getattr(connection, "connection", None)
    driver = getattr(raw, "driver_connection", raw)
    if driver is not None and hasattr(driver, "cursor"):
        with driver.cursor() as cursor:
            cursor.execute(sql)
    else:
        op.execute(sql)


def downgrade() -> None:
    # Expand-only: retain declared source freshness policies.
    op.execute("SELECT 1")
