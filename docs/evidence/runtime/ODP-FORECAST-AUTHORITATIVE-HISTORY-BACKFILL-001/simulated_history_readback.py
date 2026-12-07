"""SIMULATED Forecast history readback through the original backfill path.

Every input here is SIMULATED. This is not real-data or live validation.

Inputs are produced by the deterministic dev seed generator from seed commit
181f614275c2 (``product_ops/data_platform/synthetic_source.py`` and
``seed_sample_mongo.coerce_dates``), materialized from git into a scratch
directory and loaded by file path, never added to the product tree. The fixed
``SyntheticConfig`` below is the whole assumption table (see the README).

Path exercised, unchanged:
``product_ops.data_platform.backfill.main`` (the real CLI loop, Taipei order
windows) -> ``DataPlaneRunner`` -> ``MongoSource`` (its real window query)
-> ``PsycopgCanonicalStore`` (production constructor) -> installed
``model_ready`` views -> ``PostgresModelReadySource.load`` (forecastops spec)
-> ``expand_forecast_horizon_rows``.

Doubles, same as the 2026-12-04 Codex receipts: the Mongo collection is an
in-process double that evaluates the exact query MongoSource emits; raw
landing writes the original ``raw_<kind>`` shape. PostgreSQL is a disposable
database on the loopback PostGIS container, dropped afterwards. No cloud
read/write, training, promotion or activation happens here.

The receipt publishes aggregates only.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import time
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO))

from apps.data_platform.config import DataPlaneConfig  # noqa: E402
from apps.data_platform.contracts import ORDERS_BUSINESS_TIMEZONE, SourceKind  # noqa: E402
from apps.data_platform.dlt_runtime import RawLoadResult  # noqa: E402
from apps.data_platform.pipeline import DataPlaneRunner  # noqa: E402
from apps.data_platform.source import MongoSource  # noqa: E402
from apps.data_platform.store import PsycopgCanonicalStore  # noqa: E402
from models.model_ready.contracts import MODEL_SPECS, DataBounds  # noqa: E402
from models.model_ready.storage import ModelReadyDataError, PostgresModelReadySource  # noqa: E402
from modules.forecastops.model_contract import FORECASTOPS_HORIZON_WEEKS  # noqa: E402
from product_ops.data_platform import backfill  # noqa: E402
from product_ops.modeling.forecast_training import expand_forecast_horizon_rows  # noqa: E402
from product_ops.modeling.install_views import (  # noqa: E402
    MODEL_READY_SQL_PATH,
    ModelReadyViewInstaller,
)

SEED_COMMIT = "181f614275c2d85a104898fd787116eee6457fc5"
GENERATOR_FILES = (
    "product_ops/data_platform/synthetic_source.py",
    "product_ops/data_platform/seed_sample_mongo.py",
)
REFERENCE_KINDS = (SourceKind.MERCHANT, SourceKind.PLACE, SourceKind.DEVICE)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, check=True, capture_output=True, text=True).stdout


def _load_generator(scratch: Path) -> tuple[Any, Any, dict[str, str]]:
    digests: dict[str, str] = {}
    modules = {}
    for relative in GENERATOR_FILES:
        text = _git("show", f"{SEED_COMMIT}:{relative}")
        target = scratch / Path(relative).name
        target.write_text(text, encoding="utf-8")
        digests[relative] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        name = "product_ops.data_platform." + target.stem
        spec = importlib.util.spec_from_file_location(name, target)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        modules[target.stem] = module
    return modules["synthetic_source"], modules["seed_sample_mongo"], digests


class _Collection:
    """Evaluates MongoSource's own query; no predicate is re-derived here."""

    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = sorted(documents, key=lambda d: str(d["_id"]))
        self.queries = 0

    @classmethod
    def _match(cls, document: dict[str, Any], query: dict[str, Any]) -> bool:
        for key, condition in query.items():
            if key == "$and":
                if not all(cls._match(document, part) for part in condition):
                    return False
            elif key == "$or":
                if not any(cls._match(document, part) for part in condition):
                    return False
            else:
                value = document.get(key)
                if value is None:
                    return False
                for operator, bound in condition.items():
                    bound = str(bound) if key == "_id" else bound
                    ok = {"$gte": value >= bound, "$lt": value < bound, "$gt": value > bound}[operator]
                    if not ok:
                        return False
        return True

    def find(self, query: dict[str, Any], projection: Any = None, **_: Any) -> _Cursor:
        del projection
        self.queries += 1
        return _Cursor([d for d in self.documents if self._match(d, query)])


class _Cursor:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = documents

    def sort(self, *_: Any) -> _Cursor:
        return self

    def limit(self, count: int) -> _Cursor:
        self.documents = self.documents[:count]
        return self

    def batch_size(self, _: int) -> _Cursor:
        return self

    def __iter__(self):
        return iter([dict(d) for d in self.documents])

    def close(self) -> None:
        return None


class _Database(dict):
    client = SimpleNamespace(start_session=lambda **_: nullcontext())


class _Client:
    """Minimal installer/query client over one psycopg connection."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    @contextmanager
    def transaction(self):
        with self.connection.transaction():
            yield self

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.connection.execute(sql.replace("?", "%s"), params)

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cursor = self.connection.execute(sql.replace("?", "%s"), params)
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None


def _taipei_day(value: datetime) -> date:
    return value.astimezone(ORDERS_BUSINESS_TIMEZONE).date()


def _continuity(days: list[date]) -> dict[str, Any]:
    ordered = sorted(set(days))
    gaps = sum(1 for a, b in zip(ordered, ordered[1:], strict=False) if (b - a).days != 1)
    return {
        "count": len(ordered),
        "first": ordered[0].isoformat() if ordered else None,
        "last": ordered[-1].isoformat() if ordered else None,
        "gaps": gaps,
        "duplicates": len(days) - len(ordered),
    }


def run(args: argparse.Namespace) -> dict[str, Any]:
    import psycopg

    started = time.monotonic()
    scratch = Path(args.scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    synthetic, seeder, digests = _load_generator(scratch)
    as_of = datetime.fromisoformat(args.as_of).replace(tzinfo=UTC)
    config_values = {
        "merchant_source_id": "ODP-DEMO-FONGNIAO-001",
        "store_count": args.stores,
        "devices_per_store": 2,
        "years_of_history": 3,
        "as_of": as_of,
        "order_history_days": args.order_days,
        "orders_per_store_per_day": 2,
        "seed": 20261111,
    }
    dataset = synthetic.SyntheticDataset(synthetic.SyntheticConfig(**config_values))
    documents = seeder.bson_documents(dataset)
    orders = documents[SourceKind.ORDERS]
    cross_day = sum(1 for o in orders if _taipei_day(o["createdAt"]) != _taipei_day(o["updatedAt"]))

    admin = psycopg.conninfo.conninfo_to_dict(args.admin_dsn)
    dbname = f"odp_fahb_sim_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(autocommit=True, **admin) as connection:
        connection.execute(f'CREATE DATABASE "{dbname}"')
    params = {**admin, "dbname": dbname}
    receipt: dict[str, Any] = {}
    try:
        with psycopg.connect(**params) as connection:
            migrations = REPO / "infra/db/migrations"
            for name in ("000001_baseline_canonical_schema.sql", "000002_data_domain_canonical_entities.sql"):
                connection.execute((migrations / name).read_text(encoding="utf-8"))
            connection.execute("CREATE SCHEMA fongniao_raw")
            for kind in (*REFERENCE_KINDS, SourceKind.ORDERS):
                connection.execute(
                    f"CREATE TABLE fongniao_raw.raw_{kind.value} (source_snapshot_id TEXT PRIMARY KEY, "
                    "content_sha256 TEXT NOT NULL, run_id TEXT NOT NULL)"
                )

        # Production constructor and validation; only the connection target is injected.
        config = DataPlaneConfig(
            mongo_uri="mongodb+srv://simulated@approved.example/fongniao_prod",
            postgres_dsn="postgresql://simulated@sql.example/oday",
            batch_size=5000,
            max_records_per_run=250_000,
        )
        store = PsycopgCanonicalStore(config, connection_factory=lambda: psycopg.connect(**params))
        store.install()

        def land_raw(kind: SourceKind, envelopes: Any) -> RawLoadResult:
            with psycopg.connect(**params) as connection:
                for envelope in envelopes:
                    connection.execute(
                        f"INSERT INTO fongniao_raw.raw_{kind.value} VALUES (%s, %s, %s) "
                        "ON CONFLICT (source_snapshot_id) DO UPDATE SET "
                        "run_id = EXCLUDED.run_id, content_sha256 = EXCLUDED.content_sha256",
                        (envelope.source_snapshot_id, envelope.content_sha256, envelope.run_id),
                    )
            return RawLoadResult(kind, len(envelopes), ())

        raw_loader = SimpleNamespace(load=land_raw)
        database = _Database({kind.value: _Collection(documents[kind]) for kind in (*REFERENCE_KINDS, SourceKind.ORDERS)})
        runner = DataPlaneRunner(
            config, source=MongoSource(config, database=database), raw_loader=raw_loader, canonical_store=store,
        )

        order_days = sorted({_taipei_day(o["createdAt"]) for o in orders})
        first_day, last_day = order_days[0], order_days[-1]
        start = datetime.combine(first_day, datetime.min.time(), tzinfo=ORDERS_BUSINESS_TIMEZONE)
        end = datetime.combine(last_day + timedelta(days=2), datetime.min.time(), tzinfo=ORDERS_BUSINESS_TIMEZONE)
        cli_runs: list[dict[str, Any]] = []
        with (
            mock.patch.object(DataPlaneConfig, "from_env", classmethod(lambda cls, environment=None: config)),
            mock.patch.object(DataPlaneRunner, "from_env", classmethod(lambda cls: runner)),
        ):
            for kinds, window_start, window_end in (
                (REFERENCE_KINDS, as_of - timedelta(days=1), as_of),
                ((SourceKind.ORDERS,), start, end),
            ):
                argv = []
                for kind in kinds:
                    argv += ["--kind", kind.value]
                argv += [
                    "--start", window_start.astimezone(UTC).isoformat(),
                    "--end", window_end.astimezone(UTC).isoformat(),
                    "--partition-days", "1", "--max-partitions", "400",
                ]
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    exit_code = backfill.main(argv)
                line = next(
                    value for value in buffer.getvalue().splitlines()
                    if value.startswith(backfill.BACKFILL_RECEIPT_PREFIX)
                )
                payload = json.loads(line[len(backfill.BACKFILL_RECEIPT_PREFIX):])
                cli_runs.append({"argv": argv, "exit_code": exit_code, "status": payload["status"],
                                 "runs": payload["runs"]})

        order_runs = [r for r in cli_runs[1]["runs"] if r["source_kind"] == "orders"]
        with psycopg.connect(**params) as connection:
            client = _Client(connection)
            installed = ModelReadyViewInstaller(client).install()
            canonical = connection.execute(
                "SELECT count(*), (SELECT count(DISTINCT tenant_id) FROM data_plane.canonical_lineage "
                "WHERE source_kind = 'orders'), count(DISTINCT store_id) FROM core.transactions"
            ).fetchone()
            lineage = connection.execute(
                "SELECT count(*), count(DISTINCT source_id), count(DISTINCT run_id) "
                "FROM data_plane.canonical_lineage WHERE source_kind = 'orders'"
            ).fetchone()
            run_states = connection.execute(
                "SELECT status, partition_complete, reconciled, count(*) FROM data_plane.ingestion_runs "
                "WHERE source_kind = 'orders' GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"
            ).fetchall()
            store_days = connection.execute(
                "SELECT calendar_timezone, store_id, business_date, tenant_id FROM model_ready.forecast_store_days"
            ).fetchall()
            training = client.query(
                "SELECT tenant_id, store_id, date, is_training_eligible, exclusion_reason "
                "FROM model_ready.forecast_training_view"
            )
            spec = MODEL_SPECS["forecastops"]
            bounds = DataBounds(
                datetime.combine(first_day, datetime.min.time(), tzinfo=UTC),
                datetime.combine(last_day + timedelta(days=1), datetime.min.time(), tzinfo=UTC),
                100_000,
            )
            try:
                loaded = PostgresModelReadySource(client).load(spec, bounds)
                load_error = None
            except ModelReadyDataError as exc:
                loaded, load_error = None, str(exc)

        expected_tenant = str(synthetic_tenant(dataset))
        by_store: dict[str, list[date]] = defaultdict(list)
        utc_tenants = set()
        for zone, store_id, day, tenant in store_days:
            if zone == "UTC":
                by_store[str(store_id)].append(day)
                utc_tenants.add(str(tenant))
        eligible: dict[str, list[date]] = defaultdict(list)
        for row in training:
            if row["is_training_eligible"]:
                eligible[str(row["store_id"])].append(row["date"])
        horizon: dict[str, Any] = {"status": "not_loaded", "load_error": load_error}
        if loaded is not None:
            expanded = expand_forecast_horizon_rows(loaded.rows)
            per_horizon = Counter(int(r["horizon_weeks"]) for r in expanded)
            per_store = Counter(str(r["store_id"]) for r in expanded)
            horizon = {
                "status": "loaded",
                "relation": loaded.relation,
                "query_sha256": loaded.query_sha256,
                "daily_rows": len(loaded.rows),
                "tenants": len({str(r["tenant_id"]) for r in loaded.rows}),
                "stores": len({str(r["store_id"]) for r in loaded.rows}),
                "horizon_weeks": list(FORECASTOPS_HORIZON_WEEKS),
                "horizon_rows": len(expanded),
                "horizon_rows_by_weeks": {str(k): v for k, v in sorted(per_horizon.items())},
                "minimum_rows": spec.minimum_rows,
                "minimum_rows_met": len(expanded) >= spec.minimum_rows,
                "minimum_segment_rows": spec.minimum_segment_rows,
                "stores_below_minimum_segment_rows": sum(
                    1 for count in per_store.values() if count < spec.minimum_segment_rows
                ),
            }
        receipt = {
            "label": "SIMULATED",
            "statement": "Validated on SIMULATED data only. Not real-data, live, cloud or production validation.",
            "head_sha": _git("rev-parse", "HEAD").strip(),
            "worktree_clean": _git("status", "--porcelain", "--untracked-files=no").strip() == "",
            "generator": {"seed_commit": SEED_COMMIT, "sha256": digests, "config": {
                **{k: v for k, v in config_values.items() if k != "as_of"}, "as_of": as_of.isoformat(),
            }},
            "source": {
                "orders": len(orders),
                "orders_selected_by_two_taipei_windows": cross_day,
                "stores": len(documents[SourceKind.PLACE]),
                "first_taipei_order_day": first_day.isoformat(),
                "last_taipei_order_day": last_day.isoformat(),
            },
            "native_origin": "product_ops.data_platform.backfill.main -> DataPlaneRunner -> MongoSource -> "
                             "PsycopgCanonicalStore -> ModelReadyViewInstaller -> PostgresModelReadySource.load "
                             "-> expand_forecast_horizon_rows",
            "doubles": ["in-process Mongo collection evaluating MongoSource's emitted query",
                        "raw landing writes the original raw_<kind> shape",
                        "disposable PostgreSQL database on loopback PostGIS, dropped afterwards"],
            "cli": [{"argv": c["argv"], "exit_code": c["exit_code"], "status": c["status"],
                     "runs": len(c["runs"])} for c in cli_runs],
            "order_runs": {
                "count": len(order_runs),
                "first_partition_key": order_runs[0]["partition_key"],
                "last_partition_key": order_runs[-1]["partition_key"],
                "statuses": dict(Counter(r["status"] for r in order_runs)),
                "processed_total": sum(r["processed_count"] for r in order_runs),
                "durable_states": [list(map(str, row)) for row in run_states],
            },
            "canonical": {
                "transactions": canonical[0],
                "tenants": canonical[1],
                "stores": canonical[2],
                "order_lineage_rows": lineage[0],
                "order_lineage_distinct_sources": lineage[1],
                "order_lineage_owner_runs": lineage[2],
                "every_order_landed_once": canonical[0] == lineage[0] == lineage[1] == len(orders),
            },
            "views": {
                "sql_sha256": hashlib.sha256(MODEL_READY_SQL_PATH.read_bytes()).hexdigest(),
                "installed_sql_sha256": installed.get("sql_sha256"),
                "forecast_view_version": installed.get("forecast", {}).get("view_version"),
            },
            "forecast_store_days_utc": {
                "stores": len(by_store),
                "wrong_tenant_rows": sum(1 for t in utc_tenants if t != expected_tenant),
                "per_store_continuity": dict(Counter(
                    json.dumps(_continuity(days), sort_keys=True) for days in by_store.values()
                )),
            },
            "forecast_training_view": {
                "rows": len(training),
                "eligible_rows": sum(1 for r in training if r["is_training_eligible"]),
                "exclusion_reasons": dict(Counter(str(r["exclusion_reason"]) for r in training
                                                  if not r["is_training_eligible"])),
                "stores_with_eligible_rows": len(eligible),
                "eligible_per_store_continuity": dict(Counter(
                    json.dumps(_continuity(days), sort_keys=True) for days in eligible.values()
                )),
            },
            "training_contract": horizon,
            "proves_training_or_model_quality": False,
        }
    finally:
        with psycopg.connect(autocommit=True, **admin) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
        receipt["disposable_database_dropped"] = True
        receipt["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return receipt


def synthetic_tenant(dataset: Any) -> Any:
    from apps.data_platform.identifiers import tenant_id_for_merchant

    return tenant_id_for_merchant(dataset.config.merchant_source_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin-dsn", required=True, help="Loopback PostgreSQL admin DSN (trust, no secret)")
    parser.add_argument("--as-of", default="2026-12-02")
    parser.add_argument("--stores", type=int, default=10)
    parser.add_argument("--order-days", type=int, default=180)
    parser.add_argument("--scratch", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    receipt = run(args)
    Path(args.out).write_text(json.dumps(receipt, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    ok = (
        receipt.get("canonical", {}).get("every_order_landed_once")
        and receipt.get("training_contract", {}).get("minimum_rows_met")
        and set(receipt.get("order_runs", {}).get("statuses", {})) == {"SUCCEEDED"}
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
