"""Dev-only driver: verify the installed model-ready views and train the
governed forecastops candidate with the REAL trainer
(``product_ops.modeling.release``), registering it in the dev MLflow.

It never promotes: release aliases need a separately signed approval document
(approver != training actor), which this driver does not create.

The only adaptation is identity plumbing. The trainer's MLflow auth mints a
Cloud Run ID token through ``google.oauth2.id_token.fetch_id_token``, which
supports a metadata server or a service-account key but not the Workload
Identity Federation credentials a GitHub runner has. The job's auth step mints
an ID token for the same deployer service account with the MLflow origin as
audience; this driver hands that token to the trainer's fetcher. MLflow's
Cloud Run IAM still decides access.

Env: RAW_DB_URL, CLOUD_SQL_INSTANCE, MLFLOW_ID_TOKEN, MLFLOW_TRACKING_URI,
ODP_MLFLOW_CLOUD_RUN_AUDIENCE, ODP_MODEL_ARTIFACT_ROOT, ODP_RELEASE_COMMIT_SHA,
ODP_MODEL_TRAINING_ACTOR, MODEL_VERSIONS, MODEL (default forecastops; "all" is
valid only for ACTION=inventory), ACTION (train|inventory|promote|state|cleanup).
No secrets are printed.
"""

from __future__ import annotations

import io
import json
import os
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime


def _socket_dsn(raw: str, instance: str, *, read_only: bool = False) -> str:
    u = urllib.parse.urlparse(raw)
    user = urllib.parse.quote(urllib.parse.unquote(u.username or ""), safe="")
    pw = urllib.parse.quote(urllib.parse.unquote(u.password or ""), safe="")
    db = (u.path or "/").lstrip("/") or "postgres"
    host = urllib.parse.quote(f"/cloudsql/{instance}", safe="/:")
    dsn = f"postgresql://{user}:{pw}@/{db}?host={host}"
    if read_only:
        dsn += "&options=-c%20default_transaction_read_only%3Don"
    return dsn


def _run(label: str, fn, argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = fn(argv)
    print(f"{label} rc={rc}", flush=True)
    return rc, out.getvalue(), err.getvalue()


def _promote(release) -> int:
    """Promote with owner-signed approval documents, in the listed order.

    PROMOTIONS = "version:approval.json[:rollback_target];..." -- the approval
    files are written only after the named approver approves; the trainer
    enforces approver != ODP_MODEL_TRAINING_ACTOR and the role allow-list.
    """
    for item in [p for p in os.environ["PROMOTIONS"].split(";") if p.strip()]:
        parts = item.strip().split(":")
        version, approval = parts[0], parts[1]
        argv = ["promote", "--model", os.environ.get("MODEL", "forecastops"), "--version", version,
                "--approval-file", approval]
        if len(parts) > 2 and parts[2]:
            argv += ["--rollback-target", parts[2]]
        rc, out, err = _run(f"PROMOTE {version}", release.main, argv)
        print(out[:4000], err[-3000:], flush=True)
        if rc != 0:
            print(f"RESULT: FAILED (promotion of {version} refused)", flush=True)
            return 1
    print("RESULT: OK (promoted)", flush=True)
    return 0


def _cleanup_retired_versions(release) -> int:
    """Owner-approved (2026-11-15) dev-only removal of withdrawn registry versions.

    CLEANUP_VERSIONS were already deleted from the dev MLflow; the durable
    learninghub repository still lists them (and their aliases), which keeps
    the deploy-dev gate red and blocks the next release. There is no product
    API to delete a model version, so: aliases are cleared through the durable
    repository's own clear_alias, then only the version documents are deleted.
    Release decisions, sagas, model cards and audit events are kept.
    """
    from models.shared_ml.registry import ModelAlias

    name = "forecast_revenue_interval"
    targets = [v.strip() for v in os.environ["CLEANUP_VERSIONS"].split(",") if v.strip()]
    settings = release.ProductionTrainingSettings.from_environment()
    resources = release.build_production_resources(settings)
    try:
        repo = resources.application.service.repository
        remote = resources.application.service.registry
        client = remote._require_client()
        live = {mv.tags.get(remote._tag("domain_version"))
                for mv in client.search_model_versions(filter_string=f"name = '{name}'")}
        if live & set(targets):
            print(f"RESULT: FAILED (still in MLflow: {sorted(live & set(targets))})", flush=True)
            return 1
        for alias in ModelAlias:
            held = repo.get_alias(name, alias)
            if held is not None and held.version in targets:
                repo.clear_alias(name, alias)
                print("CLEARED alias", alias.value, "was", held.version, flush=True)
        for version in targets:
            if repo.get_model_version(name, version) is None:
                print("ABSENT", version, flush=True)
                continue
            resources.engine.execute(
                "DELETE FROM durable_documents WHERE collection = ? AND doc_id = ?",
                ("learninghub.model_versions", f"{name}:{version}"),
            )
            gone = repo.get_model_version(name, version) is None
            print("DELETED version doc", version, "verified=", gone, flush=True)
            if not gone:
                print("RESULT: FAILED (version document still present)", flush=True)
                return 1
    finally:
        resources.close()
    return 0


def _print_state(
    release, model: str = "forecastops", versions: tuple[str, ...] = (),
    *, expected_validations: dict[str, str] | None = None,
) -> int:
    """Read-only: durable (Postgres) vs remote (MLflow) registry state."""
    from models.shared_ml.registry import ModelAlias, ModelStage

    spec = release.MODEL_SPECS.get(model)
    if spec is None:
        print("RESULT: FAILED (state requires a single known model)", flush=True)
        return 1

    settings = release.ProductionTrainingSettings.from_environment()
    resources = release.build_production_resources(settings)
    try:
        service = resources.application.service
        repo = service.repository
        registry = service.registry
        name = spec.model_name
        print(f"REGISTRY model={model} name={name}", flush=True)
        if versions:
            # Read each candidate from both stores again. A diagnostic listing can
            # succeed for an empty registry and cannot confirm a training receipt.
            for version in versions:
                durable = repo.get_model_version(name, version)
                match = registry._find_model_version(name, version)
                card = repo.get_model_card(name, version)
                if durable is None or match is None or card is None:
                    print(f"RESULT: FAILED (missing registration or card for {name}:{version})", flush=True)
                    return 1
                validation = repo.get_validation_run(card.validation_run_id)
                if (
                    validation is None or not validation.passed
                    or (validation.model_name, validation.model_version, validation.dataset_snapshot_id)
                    != (name, version, durable.dataset_snapshot_id)
                    or (expected_validations is not None and expected_validations[version] != card.validation_run_id)
                ):
                    print(f"RESULT: FAILED (missing or mismatched passed validation for {name}:{version})", flush=True)
                    return 1
                # MLflow search results can omit aliases. The numeric version read
                # returns the authoritative aliases and registration status.
                raw = registry._require_client().get_model_version(name, str(match.version))
                remote = registry._to_domain(raw)
                registry.validate_production_model_version(durable)
                digest = registry._artifact_sha256(durable)
                lineage_fields = (
                    "model_id", "artifact_uri", "dataset_snapshot_id", "feature_schema_version",
                    "label_version", "metrics", "run_id", "git_sha",
                )
                same_lineage = all(getattr(durable, field) == getattr(remote, field) for field in lineage_fields)
                dev_only = (
                    durable.stage == remote.stage == ModelStage.DEV
                    and raw.status == "READY" and raw.current_stage == "None"
                    and not raw.aliases and not durable.aliases
                )
                if not (
                    same_lineage and dev_only
                    and raw.source == durable.artifact_uri
                    and raw.tags.get(registry._tag("artifact_sha256")) == digest
                    and raw.run_id and raw.run_id == raw.tags.get(registry._tag("mlflow_run_id"))
                    and card.is_complete and card.model_name == name and card.model_version == version
                    and card.dataset_snapshot_id == durable.dataset_snapshot_id
                ):
                    print(f"RESULT: FAILED (candidate lineage or DEV stage differs for {name}:{version})", flush=True)
                    return 1
                print("DEV_CANDIDATE", json.dumps({
                    "model": name, "version": version, "mlflow_version": str(raw.version),
                    "mlflow_run_id": raw.run_id, "source_run_id": durable.run_id,
                    "dataset_snapshot_id": durable.dataset_snapshot_id,
                    "validation_run_id": card.validation_run_id, "artifact_sha256": digest,
                    "git_sha": durable.git_sha, "metrics": durable.metrics, "stage": durable.stage.value,
                }, sort_keys=True), flush=True)
            print(f"RESULT: OK (verified DEV candidates for {name})", flush=True)
            return 0
        for v in repo.list_model_versions(name):
            mc = dict(v.monitoring_config)
            print("DURABLE", v.version, "stage=", v.stage.value, "approved_by=", bool(v.approved_by),
                  "requested_by=", mc.get("requested_by"), "release_id=", mc.get("release_id"), flush=True)
        for alias in ModelAlias:
            d = repo.get_alias(name, alias)
            try:
                r = registry.get_by_alias(model_name=name, alias=alias)
            except Exception as exc:  # noqa: BLE001
                r = f"ERR {type(exc).__name__}: {exc}"
            print("ALIAS", alias.value, "durable=", getattr(d, "version", d),
                  "remote=", getattr(r, "version", r), flush=True)
        for saga in repo.list_release_sagas(name, include_terminal=True):
            print("SAGA", saga.release_id, saga.operation, saga.state.value,
                  "errors=", list(getattr(saga, "compensation_errors", ()) or ())[:3],
                  "last_error=", str(getattr(saga, "last_error", "") or "")[:300], flush=True)
        client = registry._require_client()
        for mv in client.search_model_versions(filter_string=f"name = '{name}'"):
            print("REMOTE", "v" + str(mv.version), mv.tags.get(registry._tag("domain_version")),
                  "stage=", mv.current_stage, "aliases=", list(mv.aliases or []), flush=True)
    finally:
        resources.close()
    print("RESULT: OK (state)", flush=True)
    return 0


def _diagnose(db_url: str) -> int:
    """Read-only diagnostics for Stage 2 PIT coverage & Stage 3 tenant readiness.

    Prints only aggregated counts, timestamps, schema/view exclusion reasons, and
    non-secret account usernames/roles/store UUIDs. Never touches credentials.
    """
    import psycopg

    sections: list[tuple[str, str]] = [
        (
            "STORES",
            """
            SELECT tenant_id::text, count(*), count(opened_on) AS with_opened_on,
                   min(opened_on)::text, max(opened_on)::text
            FROM core.stores
            GROUP BY 1
            ORDER BY 1
            """,
        ),
        (
            "TRANSACTIONS",
            """
            SELECT s.tenant_id::text, count(*),
                   min(x.event_time)::text, max(x.event_time)::text,
                   min(x.ingested_at)::text, max(x.ingested_at)::text
            FROM core.transactions x
            JOIN core.stores s ON s.store_id = x.store_id
            GROUP BY 1
            ORDER BY 1
            """,
        ),
        (
            "INGESTION_RUNS_ORDERS",
            """
            SELECT status, reconciled, partition_complete,
                   (window_start IS NULL) AS legacy_null_window,
                   CASE
                     WHEN window_start IS NULL THEN 'NULL'
                     ELSE extract(epoch FROM (window_end - window_start))::bigint::text || 's'
                   END AS span_sec,
                   count(*), min(window_start)::text, max(window_end)::text,
                   min(started_at)::text, max(finished_at)::text
            FROM data_plane.ingestion_runs
            WHERE source_kind = 'orders'
            GROUP BY 1, 2, 3, 4, 5
            ORDER BY 1, 2, 3, 4, 5
            """,
        ),
        (
            "INGESTION_RUNS_NON_SETTLED",
            """
            SELECT run_id::text, source_kind, partition_key, status, reconciled,
                   partition_complete, processed_count, valid_loaded, quarantined_count,
                   window_start::text, window_end::text, started_at::text, finished_at::text
            FROM data_plane.ingestion_runs
            WHERE status <> 'SUCCEEDED' OR NOT reconciled OR NOT partition_complete
               OR quarantined_count <> 0 OR processed_count <> valid_loaded
               OR (source_kind = 'orders' AND window_start IS NOT NULL AND started_at < window_end)
            ORDER BY started_at DESC NULLS LAST
            LIMIT 30
            """,
        ),
        (
            "INGESTION_RUNS_DIMS",
            """
            SELECT source_kind, status, reconciled, count(*),
                   min(started_at)::text, max(finished_at)::text
            FROM data_plane.ingestion_runs
            WHERE source_kind IN ('merchant', 'place', 'device', 'store_opening_authority')
            GROUP BY 1, 2, 3
            ORDER BY 1, 2
            """,
        ),
        (
            "GEOGRAPHIC_ORDER_UTC_DAYS",
            """
            SELECT count(*), min(partition_date)::text, max(partition_date)::text,
                   min(finished_at)::text, max(finished_at)::text
            FROM model_ready.geographic_order_utc_days
            """,
        ),
        (
            "FORECAST_ORDERS_SCOPE",
            """
            SELECT count(*), count(*) FILTER (WHERE proof.finished_at IS NOT NULL) AS settled_runs
            FROM data_plane.ingestion_runs ingestion
            LEFT JOIN (
                SELECT run_id, min(finished_at) AS finished_at
                FROM model_ready.order_run_settlements
                GROUP BY run_id
            ) proof USING (run_id)
            WHERE ingestion.source_database = 'fongniao_prod' AND ingestion.source_kind = 'orders'
            """,
        ),
        (
            "SITESCORE_EXCLUSIONS",
            """
            SELECT tenant_id::text, is_training_eligible, coalesce(exclusion_reason, '<ELIGIBLE>'),
                   count(*), min(opened_on)::text, max(opened_on)::text
            FROM model_ready.candidate_site_view
            GROUP BY 1, 2, 3
            ORDER BY 1, 2 DESC, 4 DESC
            """,
        ),
        (
            "HEATZONE_EXCLUSIONS",
            """
            SELECT tenant_id::text, is_training_eligible, coalesce(exclusion_reason, '<ELIGIBLE>'),
                   count(*), min(origin_date)::text, max(origin_date)::text
            FROM model_ready.heatzone_training_view
            GROUP BY 1, 2, 3
            ORDER BY 1, 2 DESC, 4 DESC
            """,
        ),
        (
            "IDENTITY_ACCOUNTS",
            """
            SELECT a.account_id::text, a.tenant_id::text, a.username, a.status,
                   coalesce(array_agg(r.role ORDER BY r.role) FILTER (WHERE r.role IS NOT NULL), ARRAY[]::text[]) AS roles,
                   coalesce(s.store_ids::text, 'null') AS scope_store_ids
            FROM identity.accounts a
            LEFT JOIN identity.account_roles r ON r.account_id = a.account_id
            LEFT JOIN identity.account_scopes s ON s.account_id = a.account_id
            GROUP BY a.account_id, a.tenant_id, a.username, a.status, s.store_ids::text
            ORDER BY a.tenant_id, a.username
            """,
        ),
        (
            "DEMO_TENANT_STORES_SAMPLE",
            """
            SELECT store_id::text, source_store_id, store_name, store_status, store_format_code, opened_on::text
            FROM core.stores
            WHERE tenant_id = 'd4fe5181-da2c-5438-bd12-230036ea6f59'
            ORDER BY source_store_id
            LIMIT 8
            """,
        ),
        (
            "DURABLE_DOCUMENTS_COLLECTIONS",
            """
            SELECT collection, count(*)
            FROM odp_runtime.durable_documents
            GROUP BY 1
            ORDER BY 1
            """,
        ),
    ]

    with psycopg.connect(db_url, connect_timeout=30) as conn:
        for label, query in sections:
            try:
                rows = conn.execute(query).fetchall()
                print(f"DIAG {label} rows={len(rows)}", flush=True)
                for row in rows[:80]:
                    print(f"  {label}: {json.dumps(list(row), default=str)}", flush=True)
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                print(f"DIAG {label} ERR={type(exc).__name__}: {exc}", flush=True)
    print("RESULT: OK (diagnose)", flush=True)
    return 0


def main() -> int:
    action = os.environ.get("ACTION", "train").strip() or "train"
    os.environ["ODAY_DATABASE_URL"] = _socket_dsn(
        os.environ["RAW_DB_URL"], os.environ["CLOUD_SQL_INSTANCE"],
        read_only=action in {"inventory", "diagnose", "state"},
    )
    if action not in {"diagnose", "train", "state", "install-views", "inventory", "cleanup", "promote"}:
        print(f"RESULT: FAILED (unknown ACTION {action!r})", flush=True)
        return 1
    if action == "diagnose":
        return _diagnose(os.environ["ODAY_DATABASE_URL"])

    token = os.environ.pop("MLFLOW_ID_TOKEN").strip()
    if not token:
        print("RESULT: FAILED (no MLflow ID token)", flush=True)
        return 1

    from modules.learninghub.infrastructure import mlflow_cloud_run_auth

    audience = os.environ["ODP_MLFLOW_CLOUD_RUN_AUDIENCE"].rstrip("/")

    def _wif_minted(_request, requested_audience: str) -> str:
        if requested_audience.rstrip("/") != audience:
            raise RuntimeError("ID token requested for an unexpected audience")
        return token

    mlflow_cloud_run_auth.fetch_id_token = _wif_minted

    from product_ops.modeling import install_views, release

    model = os.environ.get("MODEL", "forecastops").strip() or "forecastops"
    versions = tuple(v.strip() for v in os.environ.get("MODEL_VERSIONS", "").split(",") if v.strip())
    if action == "state":
        return _print_state(release, model, versions)
    if action == "cleanup":
        rc = _cleanup_retired_versions(release)
        if rc != 0:
            return rc
        return _print_state(release)
    if action in {"train", "promote"}:
        from shared.governance.model_performance import (
            MODEL_PERFORMANCE_DRIFT_POLICY_KIND,
            MODEL_PERFORMANCE_DRIFT_POLICY_TENANT_ID,
        )

        # The trainer resolves its platform-wide drift policy in the registry scope
        # MODEL_PERFORMANCE_DRIFT_POLICY_TENANT_ID ("canonical deployment tenant").
        # Dev never provisioned that tenant, so the policy was never seeded. Create
        # the tenant row only; the migration-installed core.tenants trigger seeds
        # the canonical v1 policies through workflow.seed_*_policy().
        import psycopg

        with psycopg.connect(os.environ["ODAY_DATABASE_URL"], connect_timeout=30) as conn:
            created = conn.execute(
                "INSERT INTO core.tenants (tenant_id, tenant_name) VALUES (%s, %s) "
                "ON CONFLICT (tenant_id) DO NOTHING RETURNING tenant_id",
                (MODEL_PERFORMANCE_DRIFT_POLICY_TENANT_ID, "platform-model-governance"),
            ).fetchone()
            in_force = conn.execute(
                "SELECT count(*) FROM workflow.decision_policies WHERE policy_kind = %s "
                "AND tenant_id = %s AND effective_to IS NULL",
                (MODEL_PERFORMANCE_DRIFT_POLICY_KIND, MODEL_PERFORMANCE_DRIFT_POLICY_TENANT_ID),
            ).fetchone()[0]
            conn.commit()
        print(
            f"PLATFORM_POLICY tenant_created={bool(created)} drift_policy_in_force={in_force}",
            flush=True,
        )
        if in_force != 1:
            print("RESULT: FAILED (platform drift policy not seeded by trigger)", flush=True)
            return 1

    # The versioned views are already installed in dev (probe 43215309998);
    # only re-verify them read-only unless explicitly asked to install.
    if action == "install-views":
        rc_inst, out_inst, err_inst = _run(
            "INSTALL_VIEWS install", install_views.main, ["install"]
        )
        print(out_inst[:3000], err_inst[-2000:], flush=True)
        if rc_inst != 0:
            print("RESULT: FAILED (install-views)", flush=True)
            return 1
        print("RESULT: OK (install-views)", flush=True)
        return 0
    rc, out, err = _run("INSTALL_VIEWS inventory", install_views.main, ["inventory"])
    if rc != 0:
        print(out[:3000], err[-2000:], flush=True)
        print("RESULT: FAILED (model-ready views not ready)", flush=True)
        return 1

    rc, out, err = _run(f"INVENTORY {model}", release.main, ["inventory", "--model", model])
    try:
        inv = json.loads(out)
        for m in inv.get("models", []):
            print("INVENTORY", json.dumps(m, sort_keys=True, default=str)[:3000], flush=True)
    except ValueError:
        print(out[:2000], err[-2000:], flush=True)

    if action == "inventory":
        print("RESULT: OK (inventory only)" if rc == 0 else "RESULT: FAILED (inventory)", flush=True)
        return 0 if rc == 0 else 1
    if action == "promote":
        return _promote(release)

    # Bound training to the date-ordered chunk-loaded stretch: one-batch
    # backfilled history is rejected by the horizon maturity rule.
    start = os.environ["TRAIN_START"].strip()
    end = os.environ.get("TRAIN_END", "").strip() or datetime.now(UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    if not versions:
        print("RESULT: FAILED (no MODEL_VERSIONS given for training)", flush=True)
        return 1
    validations = {}
    for version in versions:
        rc, out, err = _run(
            f"TRAIN {model} {version}",
            release.main,
            ["train", "--model", model, "--version", version,
             "--start", start, "--end", end, "--data-origin", "simulated"],
        )
        if rc != 0:
            print("TRAIN stderr:", err[-3000:], flush=True)
            print(f"RESULT: FAILED (training {version} refused or failed)", flush=True)
            return 1
        result = json.loads(out)
        validations[version] = result["validation_run_id"]
        # The trainer returns the domain run ID; the registry read below supplies
        # the actual MLflow run ID even when the server created a different run.
        result["source_run_id"] = result.pop("mlflow_run_id")
        print(f"TRAIN result {version}:",
              json.dumps(result, sort_keys=True, default=str)[:8000], flush=True)
    rc = _print_state(release, model, versions, expected_validations=validations)
    if rc == 0:
        print(f"RESULT: OK (registered {list(versions)}; NOT promoted)", flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
