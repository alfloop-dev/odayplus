"""Install the canonical data-plane PostgreSQL control schema."""

from pathlib import Path
from typing import Protocol

from apps.data_platform.config import validate_schema_identifier


class _SchemaConnection(Protocol):
    def execute(self, sql: str) -> object: ...


def install_control_schema(
    connection: _SchemaConnection, *, control_schema: str = "data_plane",
) -> None:
    """Apply the existing idempotent DDL inside the caller's PostgreSQL transaction."""
    validate_schema_identifier("control_schema", control_schema)
    path = Path(__file__).with_name("sql") / "control_schema.sql"
    sql = path.read_text(encoding="utf-8").replace("{{control_schema}}", control_schema)
    connection.execute(sql)
