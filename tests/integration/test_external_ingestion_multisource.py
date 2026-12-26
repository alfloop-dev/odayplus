"""History of several providers in one durable store.

odayplus ingested listing, POI and administrative-boundary snapshots into the
same store. Nothing writes to it any more, but the runs are still served, so
each provider's runs have to stay separable after a restart.
"""

from __future__ import annotations

from datetime import timedelta

from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.external_data import DurableIngestionRunStore
from tests.integration.test_external_ingestion_persistence import WINDOW_END, stored_run

PROVIDERS = (
    "listing.partner_feed",
    "poi.commercial_api",
    "admin_boundary.official_dataset",
)


def test_runs_of_several_providers_stay_separable_across_a_restart(tmp_path) -> None:
    database_path = tmp_path / "multi-source.sqlite3"
    engine = SqliteEngine(database_path)
    store = DurableIngestionRunStore(SqliteDocumentStore(engine))
    for provider_id in PROVIDERS:
        for hour, reasons in enumerate([(), ("missing_required_field",)]):
            store.save(
                stored_run(
                    run_id=f"{provider_id}-{hour}",
                    provider_id=provider_id,
                    completed_at=WINDOW_END + timedelta(hours=hour),
                    quarantine_reasons=reasons if provider_id == "poi.commercial_api" else (),
                )
            )
    engine.close()

    reopened_engine = SqliteEngine(database_path)
    try:
        reopened = DurableIngestionRunStore(SqliteDocumentStore(reopened_engine))

        assert len(reopened.list_runs()) == 6
        for provider_id in PROVIDERS:
            assert [run.run_id for run in reopened.list_runs(provider_id=provider_id)] == [
                f"{provider_id}-0",
                f"{provider_id}-1",
            ]
        assert {run.run_id for run in reopened.latest_per_provider()} == {
            f"{provider_id}-1" for provider_id in PROVIDERS
        }
        assert {item.provider_id for item in reopened.freshness()} == set(PROVIDERS)
        assert [
            (row["provider_id"], row["run_id"], row["quarantine_reasons"])
            for row in reopened.quarantine_records()
        ] == [("poi.commercial_api", "poi.commercial_api-1", ["missing_required_field"])]
        assert reopened.quarantine_records(provider_id="listing.partner_feed") == []
    finally:
        reopened_engine.close()
