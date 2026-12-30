"""Durable persistence and migration helpers for ODay Plus.

Exports are loaded lazily (PEP 562) following ``shared.api.__init__`` so that
callers importing a lightweight submodule (for example
``shared.infrastructure.persistence.assisted_listing_intake`` from migration
CLIs) do not eagerly initialize unrelated LearningHub or ML dependencies
(``pandas``, ``scipy``, ``sklearn``, ``mlflow``, ``numpy``).
"""

from __future__ import annotations

from typing import Any

_EXPORTS: dict[str, str] = {
    "DEFAULT_DB_PATH": "shared.infrastructure.persistence.factory",
    "DEFAULT_SCHEMA_VERSION": "shared.infrastructure.persistence.model_ready",
    "MODEL_READY_SNAPSHOT_TYPE": "shared.infrastructure.persistence.model_ready",
    "BrandTransferObservationRepository": "shared.infrastructure.persistence.brand_transfer",
    "DatasetSnapshotMaterializer": "shared.infrastructure.persistence.model_ready",
    "DocumentStoreLineageRecorder": "shared.infrastructure.persistence.model_ready",
    "DurableAVMRepository": "shared.infrastructure.persistence.repositories",
    "DurableAdLiftRepository": "shared.infrastructure.persistence.repositories",
    "DurableAddressLocationRepository": "shared.infrastructure.persistence.repositories",
    "DurableArtifactStore": "shared.infrastructure.persistence.repositories",
    "DurableAuditLog": "shared.infrastructure.persistence.audit_log",
    "DurableBrandRepository": "shared.infrastructure.persistence.repositories",
    "DurableBrandTransferObservationRepository": "shared.infrastructure.persistence.brand_transfer",
    "DurableCommentRepository": "shared.infrastructure.persistence.operator_comments",
    "DurableDecisionPolicyRepository": "shared.infrastructure.persistence.decision_policy",
    "DurableDecisionStore": "shared.infrastructure.persistence.repositories",
    "DurableForecastOpsRepository": "shared.infrastructure.persistence.repositories",
    "DurableHeatZoneResultStore": "shared.infrastructure.persistence.repositories",
    "DurableInterventionRepository": "shared.infrastructure.persistence.repositories",
    "DurableJobQueue": "shared.infrastructure.persistence.job_queue",
    "DurableLabelRegistry": "shared.infrastructure.persistence.repositories",
    "DurableLearningHubRepository": "shared.infrastructure.persistence.repositories",
    "DurableListingRepository": "shared.infrastructure.persistence.repositories",
    "DurableMachineCycleRepository": "shared.infrastructure.persistence.repositories",
    "DurableMachineRepository": "shared.infrastructure.persistence.repositories",
    "DurableManualCorrectionRepository": "shared.infrastructure.persistence.repositories",
    "DurableNetPlanRepository": "shared.infrastructure.persistence.repositories",
    "DurableOutboxRepository": "shared.infrastructure.persistence.outbox",
    "DurablePriceOpsRepository": "shared.infrastructure.persistence.repositories",
    "DurableRealizedSiteStore": "shared.infrastructure.persistence.repositories",
    "DurableSiteScoreRepository": "shared.infrastructure.persistence.repositories",
    "DurableStoreOpsRepository": "modules.opsboard.application.store_ops",
    "DurableStoreRepository": "shared.infrastructure.persistence.repositories",
    "DurableTenantRepository": "shared.infrastructure.persistence.repositories",
    "DurableTransactionRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryAddressLocationRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryBrandRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryBrandTransferObservationRepository": "shared.infrastructure.persistence.brand_transfer",
    "InMemoryLineageRecorder": "shared.infrastructure.persistence.model_ready",
    "InMemoryMachineCycleRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryMachineRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryManualCorrectionRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryOutboxRepository": "shared.infrastructure.persistence.outbox",
    "InMemoryStoreRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryTenantRepository": "shared.infrastructure.persistence.repositories",
    "InMemoryTransactionRepository": "shared.infrastructure.persistence.repositories",
    "InvalidCorrectionError": "shared.infrastructure.persistence.repositories",
    "LineageConflictError": "shared.infrastructure.persistence.model_ready",
    "LineageManifest": "shared.infrastructure.persistence.model_ready",
    "LineageRecorder": "shared.infrastructure.persistence.model_ready",
    "MaterializationError": "shared.infrastructure.persistence.model_ready",
    "MaterializedSnapshot": "shared.infrastructure.persistence.model_ready",
    "MigrationAsset": "shared.infrastructure.persistence.migrations",
    "MigrationStep": "shared.infrastructure.persistence.migrations",
    "MissingLiveInputError": "shared.infrastructure.persistence.model_ready",
    "PersistenceBundle": "shared.infrastructure.persistence.factory",
    "PostgresDocumentStore": "shared.infrastructure.persistence.postgresql",
    "PostgresEngine": "shared.infrastructure.persistence.postgresql",
    "PostgreSQLConfigurationError": "shared.infrastructure.persistence.postgresql",
    "PostgreSQLSchemaError": "shared.infrastructure.persistence.postgresql",
    "SnapshotSink": "shared.infrastructure.persistence.model_ready",
    "SqlDecisionPolicyRepository": "shared.infrastructure.persistence.decision_policy",
    "SqlFormatConversionRepository": "shared.infrastructure.persistence.format_conversions",
    "SqliteDocumentStore": "shared.infrastructure.persistence.document_store",
    "SqliteEngine": "shared.infrastructure.persistence.engine",
    "StaleRevisionError": "shared.infrastructure.persistence.repositories",
    "build_lineage_manifest": "shared.infrastructure.persistence.model_ready",
    "build_migration_manifest_checksum": "shared.infrastructure.persistence.migrations",
    "build_persistence": "shared.infrastructure.persistence.factory",
    "discover_migration_steps": "shared.infrastructure.persistence.migrations",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    module_path = _EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(module_path), name)


def __dir__() -> list[str]:
    return sorted(__all__)
