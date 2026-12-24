"""External data application services.

The symbols are re-exported lazily (PEP 562) so importing this package does not
load the run stores or the XLSX parser for consumers that need neither.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from modules.external_data.application.ingestion_store import (
        IngestionRunRecord,
        InMemoryIngestionRunStore,
        LineageRecord,
        QuarantineRecord,
    )
    from modules.external_data.application.xlsx_import import (
        XlsxCommitReceipt,
        XlsxImportError,
        XlsxPreviewResult,
        XlsxRowError,
        commit_xlsx_import,
        export_xlsx_import_errors,
        preview_xlsx_import,
    )

__all__ = [
    "IngestionRunRecord",
    "InMemoryIngestionRunStore",
    "LineageRecord",
    "QuarantineRecord",
    "XlsxCommitReceipt",
    "XlsxImportError",
    "XlsxPreviewResult",
    "XlsxRowError",
    "commit_xlsx_import",
    "export_xlsx_import_errors",
    "preview_xlsx_import",
]

_STORE_EXPORTS = {
    "IngestionRunRecord",
    "InMemoryIngestionRunStore",
    "LineageRecord",
    "QuarantineRecord",
}
_XLSX_EXPORTS = {
    "XlsxCommitReceipt",
    "XlsxImportError",
    "XlsxPreviewResult",
    "XlsxRowError",
    "commit_xlsx_import",
    "export_xlsx_import_errors",
    "preview_xlsx_import",
}


def __getattr__(name: str) -> Any:
    if name in _STORE_EXPORTS:
        from modules.external_data.application import ingestion_store

        return getattr(ingestion_store, name)
    if name in _XLSX_EXPORTS:
        from modules.external_data.application import xlsx_import

        return getattr(xlsx_import, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)

