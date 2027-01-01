"""Explicit synthetic PostgreSQL inputs for browser queue integration.

These are test records, not real property/source/model admission or persona UAT.
No command receipt, candidate or result is manufactured by this seed. The one
job state it sets is the failed retrieval of ``linked-retrieval-failure``.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal
from uuid import uuid4

import psycopg
from alembic import command
from alembic.config import Config
from psycopg.types.json import Jsonb

from models.shared_ml.output_contracts import SITESCORE_OUTPUT_TRANSFORM
from models.shared_ml.production_runtime import ModelInferenceResult
from models.shared_ml.registry import ModelAlias, ModelStage, ModelVersion
from models.shared_ml.scoring_binding import ModelBinding
from modules.listing.domain.models import ListingDedupKey
from modules.sitescore.domain.scoring import SITESCORE_FEATURE_VERSION
from shared.auth import Role
from shared.domain.models import AddressLocation, Listing
from shared.infrastructure.persistence.assisted_listing_intake import apply_upgrade_to_database
from shared.infrastructure.persistence.operator_intake_workflow import (
    OperatorIntakeWorkflowRepository,
)
from shared.jobs.queue import AUDIT_DELIVERY_JOB_TYPES, JobDeliveryState, JobRequest, JobStatus
from tests.intake_registry_fixture import (
    APPROVER,
    MANAGER,
    OWNER,
    TENANT,
    _audit_retention_row,
    _calendar_row,
    _workflow_row,
)

SCOPE = "ISOLATED_SYNTHETIC_PG_BROWSER_NOT_PRODUCTION_ADMISSION"
RetainedBrowserHistory = Literal["assisted-entry-only", "possible-match", "retrieval-timeout", "revision", "auth-required", "policy-unknown", "linked-retrieval-failure"]


def _insert_policy(connection, row, tenant, approver, now):
    connection.execute("INSERT INTO workflow.decision_policies(policy_version_id,policy_label,policy_id,policy_version,policy_kind,"
        "tenant_id,effective_from,owner_role,approved_by,approved_at,input_contract,output_contract,change_reason,parameters,declared_inputs) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (row.policy_version_id, row.policy_label, row.policy_id, row.policy_version, row.policy_kind,
         tenant, now - timedelta(days=1), row.owner_role, approver, now - timedelta(days=1),
         "synthetic-input", "synthetic-output", SCOPE, Jsonb(dict(row.parameters)), list(row.declared_inputs)))


def headers(actor=MANAGER, *, key=None):
    return {"x-subject-id": actor, "x-tenant-id": TENANT,
            "x-roles": "site_reviewer,expansion_user", "x-operator-role": "expansion-manager",
            "x-correlation-id": str(uuid4()), "Idempotency-Key": key or str(uuid4())}


def prepare_database(database_url):
    config = Config("infra/db/migrations/alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url.replace("postgresql://", "postgresql+psycopg://").replace("%", "%%"))
    command.upgrade(config, "head")
    apply_upgrade_to_database(database_url)
    now = datetime.now(UTC)
    with psycopg.connect(database_url) as conn:
        conn.execute("INSERT INTO core.tenants(tenant_id,tenant_name) VALUES(%s,%s)", (TENANT, SCOPE))
        for actor, roles in ((MANAGER, (Role.SITE_REVIEWER, Role.EXPANSION_USER)),
                             (APPROVER, (Role.SITE_REVIEWER, Role.EXPANSION_USER, Role.DATA_OWNER, Role.RECORDS_MANAGER)),
                             (OWNER, (Role.EXPANSION_USER,))):
            conn.execute("INSERT INTO identity.accounts(account_id,tenant_id,username,email,status,created_by) "
                         "VALUES(%s,%s,%s,%s,'active','isolated-browser-fixture')",
                         (actor, TENANT, actor, actor + "@example.invalid"))
            for role in roles:
                conn.execute("INSERT INTO identity.account_roles(account_id,role,granted_by) VALUES(%s,%s,'isolated-browser-fixture')", (actor, role.value))
            conn.execute("INSERT INTO identity.account_scopes(account_id) VALUES(%s)", (actor,))
        workflow, calendar, retention = _workflow_row(), _calendar_row(at=now), _audit_retention_row()
        workflow.parameters["assignee_role_bindings"]["site-reviewer"] = Role.SITE_REVIEWER.value
        calendar.parameters.update({"coverage_from": f"{now.year - 1}-01-01", "coverage_through": f"{now.year + 1}-12-31", "date_overrides": {}})
        for row in (workflow, calendar, retention):
            _insert_policy(conn, row, TENANT, APPROVER, now)


def _terminate_process_group(process):
    if process.poll() is not None:
        return
    os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def _wait_for_browser_or_worker_failure(
    browser,
    worker_thread,
    worker_failed,
    *,
    timeout,
    servers=(),
    on_unexpected_exit=None,
    terminate_process_group=_terminate_process_group,
    poll_interval=0.1,
):
    """Wait for the browser while failing fast if the owned worker or servers exit."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        if browser.poll() is not None:
            return "browser_exited"
        if worker_failed.is_set():
            terminate_process_group(browser)
            return "worker_failed"
        if not worker_thread.is_alive():
            if worker_failed.is_set():
                terminate_process_group(browser)
                return "worker_failed"
            if on_unexpected_exit is not None:
                on_unexpected_exit(
                    "worker_exited_unexpectedly",
                    "worker_thread",
                    "Owned browser worker thread exited without recording a failure",
                )
            terminate_process_group(browser)
            return "worker_exited_unexpectedly"
        for name, process in servers:
            if process.poll() is not None:
                if on_unexpected_exit is not None:
                    on_unexpected_exit(
                        "server_exited_unexpectedly",
                        f"server:{name}",
                        f"Owned browser server {name} exited with code {process.returncode}",
                    )
                terminate_process_group(browser)
                return "server_exited_unexpectedly"
        if deadline is not None and time.monotonic() >= deadline:
            terminate_process_group(browser)
            raise subprocess.TimeoutExpired(browser.args, timeout)
        wait_slice = poll_interval if deadline is None else max(0.0, min(poll_interval, deadline - time.monotonic()))
        worker_failed.wait(wait_slice)


NATIVE_VERIFICATION_ADMISSION_KEYS = (
    "new_url_manual_admissions", "pure_manual_admissions", "new_url_parser_admissions", "new_url_matches")
_NATIVE_VERIFICATION_ROW_KEYS = ("intake_id", "job_id", "parser_run_id", "match_case_id", "outcome")


def write_native_verification_result(evidence, *, profile, destination, environ=os.environ):
    """Hand the reconciled SQL result back to the product run that asked for it.

    Only called after persisted reconciliation. The pytest exit is not known
    here, so the runner adds it; this record alone never claims native success.
    Row identifiers are copied by allow-list: no account, tenant, key or input.
    """
    import json
    from pathlib import Path

    record = {
        "run_id": environ["ODP_E2E_RUN_ID"],
        "source": {"commit_sha": environ["ODP_E2E_TESTED_SOURCE_SHA"], "tree_sha": environ["ODP_E2E_TESTED_TREE_SHA"]},
        "profile": profile,
        "web_mode": evidence["web_mode"],
        "browser_returncode": evidence["browser_returncode"],
        "worker_errors": list(evidence["worker_errors"]),
        "confirmed_intake_id": evidence["confirmed_intake_id"],
        "resolved_listing_id": evidence["resolved_listing_id"],
        **{name: [{key: str(row[key]) for key in _NATIVE_VERIFICATION_ROW_KEYS if row.get(key) is not None}
                  for row in evidence[name]] for name in NATIVE_VERIFICATION_ADMISSION_KEYS},
    }
    missing = [key for key, value in record.items() if key != "worker_errors" and value in (None, "", [])]
    missing += [name for name in NATIVE_VERIFICATION_ADMISSION_KEYS if not all(record[name])]
    assert not missing, f"Native verification is incomplete: {missing}"
    assert all(record["source"].values()), "Native verification has no tested source"
    assert record["worker_errors"] == [], "Native worker errors cannot be handed over as verified"
    destination = Path(destination)
    temporary = destination.with_name(destination.name + ".tmp")
    temporary.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(destination)


def run_native_identity_browser(database, ids, parsed, match_case, private_dir, monkeypatch, *, worm_sink_uri,
        manager_region_id=None, independent_reviewer=None, append_receipt_probe=True, url_manual_capture=None,
        url_manual_parser_registry=None, url_manual_parser_release=None,
        matching_boundary=None, matching_credentials=None, matching_policy=None, product_browser_phase=False):
    """Bridge existing native SQL fixtures to the existing browser composition.

    The parser/matcher and human accounts are actual owned preconditions. Login,
    JWT/session, HTTP commands, signed worker and readback remain their normal
    implementations. This creates no accepted command or READY receipt.
    Only the metadata transport is emulated locally; no Cloud Run IAM, Google
    token validation or production rollout is qualified by this SQL/browser case.
    """
    import json
    import os
    import re
    import secrets
    import socket
    import subprocess
    import threading
    import time
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path
    from urllib.error import HTTPError, URLError
    from urllib.parse import parse_qs, urlencode, urlsplit
    from urllib.request import Request, urlopen

    from apps.worker.oday_worker.main import ODayWorker
    from modules.opsboard.auth.jwt import SigningKey, encode_compact_jwt
    from shared.infrastructure.persistence.factory import build_persistence
    from shared.jobs.queue import JobStatus

    root = Path(__file__).resolve().parents[2]
    if product_browser_phase:
        # The full packet borrows this same owned lifecycle, not another native
        # provider. Its POC/retained-PG origins remain supplied by the runner.
        assert url_manual_capture is not None and match_case is not None
        assert os.environ.get("ODP_OPERATOR_PRODUCT_GATE") == "1"
        assert os.environ.get("INTAKE_TEST_DATABASE_URL")
    assert re.fullmatch(r"oday_native_parser_p_[0-9a-f]{16}", database.dbname), database.dbname
    private_dir.mkdir(mode=0o700)
    password, signing, session_secret, metadata_secret = (secrets.token_urlsafe(40) for _ in range(4))
    append_property = str(uuid4()) if match_case is None else None
    policy_sources = {policy: {"source_id": "browser-policy-" + uuid4().hex,
        "original_url": "https://policy-" + uuid4().hex + ".example.invalid/Listing"}
        for policy in (("APPROVED_RETRIEVAL", "ASSISTED_ENTRY_ONLY", "AUTH_REQUIRED", "SOURCE_BLOCKED", "POLICY_UNKNOWN")
            if product_browser_phase else ("SOURCE_BLOCKED", "POLICY_UNKNOWN"))}
    if product_browser_phase:
        from modules.listing.application.native_intake_retrieval import NativeIntakeRetrievalOwner
        from modules.listing.application.native_intake_retrieval_policy import (
            POLICY_ENV as RETRIEVAL_POLICY,
        )
        from modules.listing.application.native_intake_retrieval_policy import (
            SIGNING_KEY_ENV as RETRIEVAL_KEY,
        )
        from modules.listing.application.native_intake_retrieval_policy import (
            STORAGE_ENV as RETRIEVAL_STORAGE,
        )
        from tests.integration.test_native_intake_retrieval_postgresql import (
            BUCKET,
            KMS,
            RAW,
            SyntheticIO,
        )

        # Reuse the original guarded synthetic HTTP/storage seam. These local
        # policy/storage inputs are not a production source-use approval.
        monkeypatch.setenv(RETRIEVAL_POLICY, json.dumps({"policy_id": "synthetic-browser-policy-retrieval", "version": 1,
            "tenant_ids": [ids["tenant"]], "max_attempts": 2, "deadline_seconds": 120, "backoff_seconds": [0.05]}))
        monkeypatch.setenv(RETRIEVAL_STORAGE, json.dumps({"version": 1, "global_max_concurrency": 2, "storage_bindings": [
            {"tenant_id": ids["tenant"], "bucket": BUCKET, "kms_key_name": KMS,
             "residency_mode": "TW_ONLY", "retention_class": "STANDARD"}]}))
        monkeypatch.setenv(RETRIEVAL_KEY, "synthetic-browser-retrieval-separate-key-" * 2)
        monkeypatch.setenv("ODP_RESIDENCY_APPROVED_BUCKETS_TW_ONLY",
            os.environ["ODP_RESIDENCY_APPROVED_BUCKETS_TW_ONLY"] + "," + BUCKET)
    credentials = {"username": "synthetic-manager-" + ids["reviewer"], "password": password,
        "actor_id": ids["reviewer"], "tenant_id": ids["tenant"], "intake_id": parsed["intake_id"],
        "match_case_id": match_case["match_case_id"] if match_case else None, "manager_region_id": manager_region_id,
        "outside_intake_id": ids["intake"], "context_property_ids": [ids["target"], ids["split_target"]],
        "append_property_id": append_property, "append_receipt_probe": append_receipt_probe,
        "url_manual": None,
        "pure_manual": None,
        "policy_sources": policy_sources,
        "find_areas_zone_ids": [str(uuid4()), str(uuid4())] if product_browser_phase else [],
        # Explicit test URLs, not admitted sources or a fixture retrieval path.
        "fresh_urls": {kind: "https://browser-fresh.example.invalid/" + ids["tenant"] + "/" + kind
            for kind in ("presentation", "durability", "duplicate", "replay", "keyboard", "landmarks")},
        "independent_reviewer": {"actor_id": independent_reviewer, "username": "synthetic-manager-" + independent_reviewer,
            "password": password} if independent_reviewer else None}
    if product_browser_phase:
        credentials["fresh_urls"]["find_areas"] = "https://browser-fresh.example.invalid/" + ids["tenant"] + "/find-areas"
    hash_script = "const a=require('argon2');a.hash(process.env.OWNED_BROWSER_PASSWORD,{type:a.argon2id,memoryCost:65536,timeCost:3,parallelism:1}).then(h=>process.stdout.write(h))"
    phc = subprocess.check_output(["node", "-e", hash_script], cwd=root,
        env={**os.environ, "OWNED_BROWSER_PASSWORD": password}, text=True)
    now = datetime.now(UTC)
    with database.connect() as connection:
        from modules.listing.application.native_intake_url_identity import NATIVE_URL_RULE_VERSION

        # The upstream parser fixture's defer_audit() postpones its own audit
        # jobs by a day to isolate internal execution. That test-only deferral
        # must not survive into this long-lived runtime composition: restore
        # normal eligibility for only this tenant's queued deferred audits.
        # The existing worker must actually deliver them to the original sink;
        # no audit row, job, age or five-minute admission guard is discarded.
        deferred_fixture_audits = [str(row[0]) for row in connection.execute(
            "UPDATE odp_runtime.durable_jobs SET available_at=clock_timestamp() "
            "WHERE job_type='canonical-audit-delivery' AND status=%s "
            "AND payload_json->>'tenant_id'=%s AND available_at>clock_timestamp() RETURNING job_id",
            (JobStatus.QUEUED.value, ids["tenant"])).fetchall()]
        assert deferred_fixture_audits

        # Explicit isolated registry premises, never real source admission.
        # Native5 retains its two negative rows; only full130 exercises the
        # additional three policies through the same SQL/worker composition.
        for policy, source in policy_sources.items():
            connection.execute("INSERT INTO intake.source_registry (source_id,display_name,allowed_hosts,"
                "canonicalization_rule_version,retrieval_mode,policy_owner_subject_id,production_enabled,kill_switch) "
                "VALUES (%s,%s,%s,%s,%s,%s,true,false)",
                (source["source_id"], SCOPE, [urlsplit(source["original_url"]).hostname],
                 NATIVE_URL_RULE_VERSION, policy, ids["actor"]))
            if policy in {"APPROVED_RETRIEVAL", "ASSISTED_ENTRY_ONLY", "AUTH_REQUIRED"}:
                connection.execute("UPDATE intake.source_registry SET legal_approval_ref='synthetic-browser-legal',"
                    "license_approval_ref='synthetic-browser-license',review_expires_at=clock_timestamp()+interval '1 hour',"
                    "requests_per_minute=5,concurrent_requests=1 WHERE source_id=%s", (source["source_id"],))
                # AUTH deliberately has no separate account/manual approval.
        if url_manual_capture is not None:
            original_url, source_id = connection.execute("SELECT original_url,source_id FROM intake.intakes "
                "WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], parsed["intake_id"])).fetchone()
            assert source_id.startswith("native-parser-") and source_id.endswith(".manual")
            credentials["url_manual"] = {"original_url": original_url.rsplit("/", 1)[0] + "/BrowserFreshListing-" + uuid4().hex,
                "fields": {"address": "Explicit synthetic browser manual address 29", "rent": 43210, "areaPing": 42.5}}
            # A separate no-URL source premise for the same web form. It has no
            # host to match, so only the submitted identifier can select it.
            from modules.listing.application.native_intake_source_policy_rules import (
                NATIVE_MANUAL_SOURCE_RULE_VERSION,
            )

            manual_source = source_id.removesuffix(".manual") + ".browser-no-url"
            connection.execute("INSERT INTO intake.source_registry (source_id,display_name,allowed_hosts,"
                "canonicalization_rule_version,retrieval_mode,legal_approval_ref,license_approval_ref,review_expires_at,"
                "policy_owner_subject_id,production_enabled,kill_switch,requests_per_minute,concurrent_requests) "
                "VALUES (%s,%s,ARRAY[]::text[],%s,'ASSISTED_ENTRY_ONLY','synthetic-browser-legal','synthetic-browser-license',"
                "clock_timestamp()+interval '1 hour',%s,true,false,0,0)",
                (manual_source, SCOPE, NATIVE_MANUAL_SOURCE_RULE_VERSION, ids["actor"]))
            credentials["pure_manual"] = {"source_id": manual_source,
                "fields": {"address": "Explicit synthetic browser no-URL address 31", "rent": 38765, "areaPing": 27.5}}
        scope_keys = ("brand_id", "region_id", "assigned_area_id", "heat_zone_id")
        actual_scope = connection.execute("SELECT brand_id,region_id,assigned_area_id,heat_zone_id FROM intake.intakes "
            "WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], parsed["intake_id"])).fetchone()
        credentials["fresh_scope"] = {key: str(value) if value is not None else None for key, value in zip(scope_keys, actual_scope, strict=True)}
        assert credentials["fresh_scope"]["region_id"] == manager_region_id
        if manager_region_id:
            assert connection.execute("SELECT region_id FROM intake.intakes WHERE tenant_id=%s AND intake_id=%s",
                (ids["tenant"], ids["intake"])).fetchone()[0] is None
        if match_case is None:
            assert independent_reviewer
            assert connection.execute("SELECT count(*) FROM identity.match_cases WHERE tenant_id=%s AND intake_id=%s",
                (ids["tenant"], parsed["intake_id"])).fetchone()[0] == 0
        if append_property:
            address = "Explicit synthetic additional root " + append_property
            connection.execute("INSERT INTO identity.properties(property_id,tenant_id,normalized_address,address_fingerprint,region_id) "
                "VALUES(%s,%s,%s,%s,%s)", (append_property, ids["tenant"], address, sha256(address.encode()).hexdigest(), manager_region_id))
        for account in [ids["reviewer"], *([independent_reviewer] if independent_reviewer else [])]:
            connection.execute("INSERT INTO identity.password_credentials(account_id,phc_hash) VALUES(%s,%s)", (account, phc))
            connection.execute("UPDATE identity.account_scopes SET modules='[\"listing\",\"operator_console\"]'::jsonb,region_ids=%s WHERE account_id=%s",
                (Jsonb([manager_region_id] if manager_region_id else []), account))
            connection.execute("INSERT INTO identity.account_roles(account_id,role,granted_by) VALUES(%s,'expansion_user','isolated-browser-fixture')",
                (account,))
        connection.execute("INSERT INTO identity.account_roles(account_id,role,granted_by) VALUES(%s,'records_manager','isolated-browser-fixture')",
            (ids["actor"],))
        rows = [replace(row, policy_version_id=row.policy_label + ":" + ids["tenant"], tenant_id=ids["tenant"],
            approved_by=ids["actor"]) for row in (_workflow_row(), _calendar_row(at=now), _audit_retention_row())]
        rows[0].parameters["calendar_version_id"] = rows[1].policy_version_id
        rows[0].parameters["assignee_role_bindings"]["site-reviewer"] = Role.SITE_REVIEWER.value
        rows[1].parameters.update(coverage_from=f"{now.year-1}-01-01", coverage_through=f"{now.year+1}-12-31", date_overrides={})
        for row in rows:
            _insert_policy(connection, row, ids["tenant"], ids["actor"], now)

    def port():
        with socket.socket() as selected:
            selected.bind(("127.0.0.1", 0))
            return selected.getsockname()[1]

    api_port, web_port = port(), port()
    api_url, web_url = f"http://127.0.0.1:{api_port}", f"http://localhost:{web_port}"
    metadata_token = encode_compact_jwt({
        "iss": "urn:odp:isolated-browser:metadata-emulator", "sub": "owned-native-browser-web",
        "aud": api_url, "iat": int(time.time()), "exp": int(time.time()) + 600,
    }, SigningKey(kid="owned-browser-metadata", algorithm="HS256", secret=metadata_secret.encode()))
    metadata_counts = {"accepted": 0, "rejected": 0, "other": 0}
    metadata_lock = threading.Lock()

    class OwnedMetadata(BaseHTTPRequestHandler):
        def do_GET(self):
            target = urlsplit(self.path)
            identity_path = target.path == "/computeMetadata/v1/instance/service-accounts/default/identity"
            accepted = (identity_path
                        and parse_qs(target.query, keep_blank_values=True) == {"audience": [api_url], "format": ["full"]}
                        and self.headers.get("metadata-flavor") == "Google")
            with metadata_lock:
                bucket = ("accepted" if accepted else "rejected") if identity_path else "other"
                metadata_counts[bucket] += 1
            body = metadata_token.encode() if accepted else b"Owned metadata request rejected"
            self.send_response(200 if accepted else 403)
            self.send_header("metadata-flavor", "Google")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    credentials["api_url"] = api_url
    credentials["web_url"] = web_url
    scenario = private_dir / "native-scenario.json"
    scenario.write_text(json.dumps(credentials))
    scenario.chmod(0o600)
    common = {"ODAY_DATABASE_URL": database.url(), "ODP_IDENTITY_DATABASE_URL": database.url(),
        "ODP_AUTH_MODE": "local", "ODP_AUTH_LOCAL_AUDIENCES": "oday-plus",
        "ODP_IDENTITY_TOKEN_SIGNING_KEY": signing, "ODP_AUDIT_WORM_SINK_URI": worm_sink_uri,
        "OPERATOR_TENANT_ID": ids["tenant"], "MLFLOW_DISABLE_AGENT_HINT": "1"}
    for key, value in common.items():
        monkeypatch.setenv(key, value)
    api_env = {**os.environ, "ODP_SCORE_BROWSER_DATABASE_URL": database.url(),
        "ODP_SCORE_BROWSER_MODE": "isolated-synthetic", "ODP_SCORE_BROWSER_CONTROL_KEY": secrets.token_urlsafe(40),
        "ODP_PRODUCT_MODE": "poc", "ODP_PERSISTENCE": "postgresql"}
    web_env = {**os.environ, "ODP_PRODUCT_MODE": "production", "NEXT_PUBLIC_ODP_PRODUCT_MODE": "production",
        "ODP_WEB_SESSION_SECRET": session_secret, "ODP_WEB_BASE_URL": web_url, "ODP_API_BASE_URL": api_url,
        "ODP_API_SERVICE_AUDIENCE": api_url,
        "ODP_DATA_BINDING_MODE": "live", "NEXT_PUBLIC_ODP_DATA_BINDING_MODE": "live",
        "ODP_REQUIRE_LIVE_DATA": "true", "ODP_E2E_MODE": "false", "NEXT_PUBLIC_ODP_E2E_MODE": "false"}
    processes, streams, worker_errors, worker_failures = [], [], [], []
    worker_lock = threading.Lock()
    worker_failed = threading.Event()
    stop = threading.Event()
    worker_bundle = None
    worker_thread = None
    metadata_server = None
    metadata_thread = None
    url_admissions = []
    pure_manual_admissions = []
    url_parser_admissions = []
    url_matches = []
    policy_admissions = {policy: [] for policy in ("SOURCE_BLOCKED", "POLICY_UNKNOWN")}
    fetch_policy_admissions = {policy: [] for policy in policy_sources} if product_browser_phase else {}
    fetch_io = None
    assignment_controls = []
    assignment_control_phases = ("target-revoked", "target-restored", "actor-revoked", "actor-restored")
    secrets_to_redact = (password, signing, session_secret, metadata_secret, metadata_token, database.url())

    def _redact(text):
        redacted = str(text)
        for value in secrets_to_redact:
            if value:
                redacted = redacted.replace(value, "[REDACTED]")
        return redacted

    def record_worker_failure(*, kind, stage, error_class, detail, job_id=None, job_type=None,
            job_status=None, delivery_state=None, workflow_status=None, error_code=None, intake_id=None):
        entry = {
            "kind": str(kind),
            "stage": str(stage),
            "occurred_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "error_class": str(error_class)[:96],
            "detail": _redact(detail)[:500],
        }
        for key, value in (
            ("job_id", job_id),
            ("job_type", job_type),
            ("job_status", job_status),
            ("delivery_state", delivery_state),
            ("workflow_status", workflow_status),
            ("error_code", _redact(error_code)[:128] if error_code is not None else None),
            ("intake_id", intake_id),
        ):
            if value is not None:
                entry[key] = str(value)
        summary = f"{entry['error_class']}: {entry['detail']} (kind={entry['kind']}, stage={entry['stage']})"
        if job_id is not None:
            summary += f" [job_id={job_id}, job_type={job_type}, status={workflow_status or job_status}]"
        with worker_lock:
            worker_failures.append(entry)
            worker_errors.append(summary)
        worker_failed.set()

    def _audit_backlog_snapshot():
        if worker_bundle is None:
            return {"status": "not_initialized"}
        from shared.audit.backlog import (
            AuditBacklogBlocked,
            AuditBacklogUnavailable,
            CanonicalAuditBacklog,
        )

        try:
            health = CanonicalAuditBacklog(worker_bundle.engine).inspect(ids["tenant"])
            return {
                "status": "blocked" if health.blocked else "observed",
                "pending": health.pending,
                "oldest_seconds": round(health.oldest_seconds, 3),
                "blocked": health.blocked,
            }
        except (AuditBacklogBlocked, AuditBacklogUnavailable) as exc:
            return {"status": "blocked" if isinstance(exc, AuditBacklogBlocked) else "unavailable",
                    "error_class": type(exc).__name__}
        except Exception as exc:
            return {"status": "error", "error_class": type(exc).__name__}

    def write_worker_failure_report():
        with worker_lock:
            if not worker_failures:
                return
            payload = {
                "first_failure": worker_failures[0],
                "failures": list(worker_failures),
                "audit_backlog": _audit_backlog_snapshot(),
            }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        targets = [private_dir / "worker-failure.json"]
        if extra := os.environ.get("ODP_NATIVE_WORKER_FAILURE_FILE"):
            targets.append(Path(extra))
        for target in targets:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(serialized, encoding="utf-8")
                target.chmod(0o600)
            except OSError:
                pass

    class _ObservedJobFailure(Exception):
        def __init__(self, record):
            super().__init__(record["detail"])
            self.record = record

    def _inspect_terminal_job_failure(connection, *, stage, job_id=None, intake_id=None):
        if job_id is not None:
            row = connection.execute(
                "SELECT d.job_id, d.job_type, d.status, d.delivery_state, d.error_message, "
                "w.status, w.last_error, w.aggregate_id "
                "FROM odp_runtime.durable_jobs d "
                "LEFT JOIN workflow.jobs w ON w.job_id::text = d.job_id AND w.tenant_id = %s "
                "WHERE d.job_id = %s AND ("
                "d.status IN ('failed', 'cancelled') OR d.delivery_state = 'dead_letter' "
                "OR w.status IN ('FAILED', 'DEAD_LETTER', 'CANCELLED')) LIMIT 1",
                (ids["tenant"], str(job_id)),
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT d.job_id, d.job_type, d.status, d.delivery_state, d.error_message, "
                "w.status, w.last_error, w.aggregate_id "
                "FROM odp_runtime.durable_jobs d "
                "LEFT JOIN workflow.jobs w ON w.job_id::text = d.job_id "
                "WHERE (w.tenant_id = %s OR d.payload_json->>'tenant_id' = %s) AND ("
                "d.status IN ('failed', 'cancelled') OR d.delivery_state = 'dead_letter' "
                "OR w.status IN ('FAILED', 'DEAD_LETTER', 'CANCELLED')) "
                "ORDER BY d.created_at ASC, d.job_id ASC LIMIT 1",
                (ids["tenant"], ids["tenant"]),
            ).fetchone()
        if not row:
            return None
        row_job_id, row_job_type, d_status, delivery_state, d_error, w_status, w_last_error, aggregate_id = row
        error_code = None
        error_class = "TerminalJobFailure"
        if isinstance(w_last_error, str):
            try:
                w_last_error = json.loads(w_last_error)
            except ValueError:
                w_last_error = None
        if isinstance(w_last_error, dict):
            raw_code = w_last_error.get("code")
            raw_class = w_last_error.get("error_class")
            if raw_code is not None:
                error_code = str(raw_code)
            if isinstance(raw_class, str) and raw_class:
                error_class = raw_class
        detail = d_error or error_code or f"job settled to {w_status or d_status}"
        return {
            "kind": "job_failed",
            "stage": stage,
            "error_class": error_class,
            "detail": detail,
            "job_id": str(row_job_id),
            "job_type": str(row_job_type) if row_job_type is not None else None,
            "job_status": str(d_status) if d_status is not None else None,
            "delivery_state": str(delivery_state) if delivery_state is not None else None,
            "workflow_status": str(w_status) if w_status is not None else None,
            "error_code": error_code,
            "intake_id": str(intake_id) if intake_id is not None else (str(aggregate_id) if aggregate_id is not None else None),
        }

    if url_manual_capture is not None:
        from modules.listing.application.native_intake_parser import NativeIntakeParserOwner
        from shared.infrastructure.persistence.factory import PersistenceBundle

        assert independent_reviewer and independent_reviewer != ids["reviewer"]
        assert url_manual_parser_registry is not None and url_manual_parser_release is not None
        assert matching_boundary is not None and matching_credentials is not None and matching_policy
        original_manual_factory = PersistenceBundle.canonical_intake_assisted_entry

        def parser_factory(bundle, **kwargs):
            # Trusted local composition supplies the original explicit archive
            # registry and storage transport. All positive owner checks remain.
            return NativeIntakeParserOwner(bundle.canonical_identity_graph(),
                artifact_registry=url_manual_parser_registry, storage_factory=url_manual_capture.factory, **kwargs)

        def manual_factory(bundle, **kwargs):
            kwargs.setdefault("snapshot_transport_factory", url_manual_capture.factory)
            return original_manual_factory(bundle, **kwargs)

        monkeypatch.setattr(PersistenceBundle, "canonical_intake_assisted_entry", manual_factory)
        monkeypatch.setattr(PersistenceBundle, "canonical_intake_parser", parser_factory)

    def launch(command, environment, label, cwd=root):
        stream = (private_dir / (label + ".log")).open("w")
        streams.append(stream)
        process = subprocess.Popen(command, cwd=cwd, env=environment, stdout=stream,
            stderr=subprocess.STDOUT, start_new_session=True)
        processes.append(process)
        return process

    def ready(url, process):
        until = time.monotonic() + 90
        while time.monotonic() < until:
            assert process.poll() is None, "Owned browser server stopped: " + url
            try:
                with urlopen(url, timeout=2) as response:
                    if response.status == 200:
                        return
            except (URLError, TimeoutError, OSError):
                pass
            time.sleep(0.1)
        raise AssertionError("Owned browser server not ready: " + url)

    def work():
        worker = ODayWorker(worker_bundle, worker_id="owned-native-browser-worker")
        # Drive only this new browser Intake's real committed events through
        # the existing four admission owners. Do not run the source-wide
        # parser/matcher scheduler against the original CASE_CONTEXT Intake.
        admissions = [worker_bundle.canonical_intake_start, worker_bundle.canonical_intake_identity,
            worker_bundle.canonical_intake_source_policy, worker_bundle.canonical_intake_assisted_entry]

        def admit_browser_event(connection, locator, receipts, phases, *, retrieval=False, column="original_url", stage="admit_browser_event"):
            if len(receipts) == phases:
                return
            if not receipts:
                assert column in {"original_url", "source_id"}
                row = connection.execute(f"SELECT intake_id FROM intake.intakes WHERE tenant_id=%s AND {column}=%s",
                    (ids["tenant"], locator)).fetchall()
                if not row:
                    return
                assert len(row) == 1
                intake_id = str(row[0][0])
                events = connection.execute("SELECT event_id FROM workflow.outbox_events WHERE tenant_id=%s "
                    "AND aggregate_type='intake' AND aggregate_id=%s AND event_type='intake.submitted'",
                    (ids["tenant"], intake_id)).fetchall()
            else:
                previous = receipts[-1]
                intake_id = str(previous["intake_id"])
                job = connection.execute("SELECT d.status,w.result FROM odp_runtime.durable_jobs d JOIN workflow.jobs w "
                    "ON w.job_id::text=d.job_id WHERE w.tenant_id=%s AND w.job_id=%s",
                    (ids["tenant"], previous["job_id"])).fetchone()
                if not job or job[0] != JobStatus.SUCCEEDED.value or job[1] is None:
                    failure = _inspect_terminal_job_failure(connection, stage=stage,
                        job_id=previous["job_id"], intake_id=intake_id)
                    if failure is not None:
                        raise _ObservedJobFailure(failure)
                    return
                result = job[1]
                assert result["intake_id"] == intake_id
                if len(receipts) < 3 or retrieval:
                    if len(receipts) == 3:
                        assert phases == 4 and result["processing_state"] == "RETRIEVING"
                    events = [(result["outbox_event_id"],)]
                else:
                    assert phases == 4 and result["processing_state"] == "AWAITING_ASSISTED_ENTRY"
                    events = connection.execute("SELECT event_id FROM workflow.outbox_events WHERE tenant_id=%s "
                        "AND aggregate_type='intake_assisted_entry' AND event_type='intake.assisted_entry_requested' "
                        "AND payload->'payload'->>'intake_id'=%s", (ids["tenant"], intake_id)).fetchall()
                    if not events:
                        return
            assert len(events) == 1
            factory = worker_bundle.canonical_intake_retrieval if retrieval and len(receipts) == 3 else admissions[len(receipts)]
            receipt = factory().admit_event(ids["tenant"], str(events[0][0]))
            assert receipt["intake_id"] == intake_id
            if retrieval and len(receipts) == 3:
                assert fetch_io is not None
                fetch_io.job_id = receipt["job_id"]
            receipts.append(receipt)

        def match_browser_manual(connection):
            if len(url_admissions) != 4 or url_matches:
                return
            job = connection.execute("SELECT status FROM odp_runtime.durable_jobs WHERE job_id=%s",
                (str(url_admissions[-1]["job_id"]),)).fetchone()
            if not job or job[0] != JobStatus.SUCCEEDED.value:
                failure = _inspect_terminal_job_failure(connection, stage="match_browser_manual:assisted_entry",
                    job_id=url_admissions[-1]["job_id"], intake_id=url_admissions[-1].get("intake_id"))
                if failure is not None:
                    raise _ObservedJobFailure(failure)
                return
            rows = connection.execute("SELECT i.intake_id,s.source_snapshot_id,i.version,i.processing_state "
                "FROM intake.intakes i JOIN intake.source_snapshots s "
                "ON s.tenant_id=i.tenant_id AND s.intake_id=i.intake_id "
                "WHERE i.tenant_id=%s AND i.original_url=%s AND s.capture_method='MANUAL_ENTRY'",
                (ids["tenant"], credentials["url_manual"]["original_url"])).fetchall()
            assert len(rows) == 1
            intake_id, snapshot_id, version, state = rows[0]
            assert str(intake_id) != parsed["intake_id"]
            if not url_parser_admissions:
                assert state == "PARSING" and snapshot_id is not None
                url_parser_admissions.append(worker_bundle.canonical_intake_parser().admit(
                    ids["tenant"], str(intake_id), str(snapshot_id), url_manual_parser_release,
                    expected_version=version))
                return
            parser_job = connection.execute("SELECT status FROM odp_runtime.durable_jobs WHERE job_id=%s",
                (str(url_parser_admissions[0]["job_id"]),)).fetchone()
            if not parser_job or parser_job[0] != JobStatus.SUCCEEDED.value:
                failure = _inspect_terminal_job_failure(connection, stage="match_browser_manual:parser",
                    job_id=url_parser_admissions[0]["job_id"], intake_id=intake_id)
                if failure is not None:
                    raise _ObservedJobFailure(failure)
                return
            assert state == "MATCHING"
            proposal = worker_bundle.canonical_match_cases().match_parser_result(
                ids["tenant"], str(intake_id), expected_intake_version=version,
                policy_version_id=matching_policy, boundary=matching_boundary, credentials=matching_credentials)
            assert proposal["intake_id"] == str(intake_id) and proposal["outcome"] == "NEW"
            url_matches.append(proposal)

        def assignment_revocation_control(connection):
            # Closed test-only handshake in this original fixture lifetime. The
            # browser pauses its real PUT after directory lookup; only these
            # two already-created accounts can lose/regain their existing role.
            # No product endpoint, directory override or workflow row is added.
            request = private_dir / "native-assignment-control.json"
            if not request.exists():
                return
            phase = json.loads(request.read_text())
            if assignment_controls and phase == assignment_controls[-1]:
                return
            assert len(assignment_controls) < len(assignment_control_phases)
            assert phase == assignment_control_phases[len(assignment_controls)]
            account = independent_reviewer if phase.startswith("target-") else ids["reviewer"]
            assert account and account != ids["actor"]
            if phase.endswith("-revoked"):
                changed = connection.execute("DELETE FROM identity.account_roles WHERE account_id=%s AND role='site_reviewer' "
                    "RETURNING account_id", (account,)).fetchall()
                assert len(changed) == 1
            else:
                connection.execute("INSERT INTO identity.account_roles(account_id,role,granted_by) "
                    "VALUES(%s,'site_reviewer','synthetic-fixture')", (account,))
            assignment_controls.append(phase)
            ack = private_dir / "native-assignment-control-ack.json"
            temporary = ack.with_suffix(".tmp")
            temporary.write_text(json.dumps(phase))
            temporary.replace(ack)

        current_stage = "worker_connect"
        try:
            with database.connect() as connection:
                connection.autocommit = True
                while not stop.is_set():
                    try:
                        current_stage = "assignment_revocation_control"
                        assignment_revocation_control(connection)
                        if credentials["url_manual"] is not None:
                            current_stage = "admit_url_manual"
                            admit_browser_event(connection, credentials["url_manual"]["original_url"], url_admissions, 4,
                                stage=current_stage)
                            current_stage = "match_browser_manual"
                            match_browser_manual(connection)
                        if credentials["pure_manual"] is not None:
                            current_stage = "admit_pure_manual"
                            admit_browser_event(connection, credentials["pure_manual"]["source_id"], pure_manual_admissions, 4,
                                column="source_id", stage=current_stage)
                        for policy, receipts in policy_admissions.items():
                            current_stage = f"admit_policy:{policy}"
                            admit_browser_event(connection, policy_sources[policy]["original_url"], receipts, 3,
                                stage=current_stage)
                        for policy, receipts in fetch_policy_admissions.items():
                            retrieval = policy == "APPROVED_RETRIEVAL"
                            current_stage = f"admit_fetch_policy:{policy}"
                            admit_browser_event(connection, policy_sources[policy]["original_url"] + "/FetchPolicy", receipts,
                                4 if retrieval else 3, retrieval=retrieval, stage=current_stage)
                        current_stage = "worker_run_once"
                        executed = worker.run_once()
                        current_stage = "check_terminal_jobs"
                        if executed:
                            failure = _inspect_terminal_job_failure(connection, stage=current_stage)
                            if failure is not None:
                                raise _ObservedJobFailure(failure)
                        else:
                            stop.wait(0.1)
                    except _ObservedJobFailure as observed:
                        record_worker_failure(**observed.record)
                        return
                    except Exception as error:
                        record_worker_failure(
                            kind="worker_exception",
                            stage=current_stage,
                            error_class=type(error).__name__,
                            detail=str(error),
                        )
                        return
        except Exception as error:
            record_worker_failure(
                kind="worker_exception",
                stage=current_stage,
                error_class=type(error).__name__,
                detail=str(error),
            )

    try:
        worker_bundle = build_persistence(mode="postgresql")
        if product_browser_phase:
            fetch_io = SyntheticIO(worker_bundle.canonical_identity_graph(), database)
            monkeypatch.setattr(type(worker_bundle), "canonical_intake_retrieval",
                lambda bundle: NativeIntakeRetrievalOwner(bundle.canonical_identity_graph(),
                    http_transport=fetch_io, snapshot_transport_factory=fetch_io.factory))
            from modules.heatzone.workers import HeatZoneBatchScoreResult
            from tests.unit.test_operator_canonical_heat_zones import zone_result

            # Original recorded-score fixture seam, not a model execution or
            # source admission. These explicit synthetic rows supply the real
            # scoped FindAreas read/navigation; they grant no Intake scope.
            worker_bundle.heatzone_store_for_tenant(ids["tenant"]).put(HeatZoneBatchScoreResult(
                job_id=str(uuid4()), status="succeeded", tenant_id=ids["tenant"], completed_at=now,
                scores=tuple(zone_result(zone, rank=rank) for rank, zone in
                    enumerate(credentials["find_areas_zone_ids"], 1))))
        metadata_server = ThreadingHTTPServer(("127.0.0.1", 0), OwnedMetadata)
        metadata_thread = threading.Thread(target=metadata_server.serve_forever, daemon=True)
        metadata_thread.start()
        web_env["GCE_METADATA_HOST"] = f"127.0.0.1:{metadata_server.server_port}"
        metadata_url = (f"http://{web_env['GCE_METADATA_HOST']}/computeMetadata/v1/instance/"
                        "service-accounts/default/identity")
        for audience, headers in ((api_url, {}), ("urn:wrong-owned-audience", {"metadata-flavor": "Google"})):
            try:
                with urlopen(Request(metadata_url + "?" + urlencode({"audience": audience, "format": "full"}),
                                     headers=headers), timeout=2):
                    raise AssertionError("Owned metadata accepted an invalid request")
            except HTTPError as error:
                assert error.code == 403
        api = launch([str(Path(os.sys.executable)), "-m", "uvicorn", "tests.support.intake_score_browser_server:app",
            "--host", "127.0.0.1", "--port", str(api_port)], api_env, "api")
        ready(api_url + "/_synthetic/health", api)
        # The transport fixture's issuer/key cannot authenticate an API user.
        try:
            with urlopen(Request(api_url + "/api/v1/canonical-intakes",
                                 headers={"authorization": "Bearer " + metadata_token}), timeout=2):
                raise AssertionError("Metadata fixture acquired end-user authority")
        except HTTPError as error:
            assert error.code == 401
        web = launch(["npm", "run", "start", "--workspace=@oday-plus/web", "--", "-p", str(web_port),
            "--hostname", "127.0.0.1"], web_env, "web")
        ready(web_url + "/login", web)
        worker_thread = threading.Thread(target=work, daemon=True)
        worker_thread.start()
        if product_browser_phase:
            browser_env = {**os.environ, "ODP_NATIVE_BROWSER_SCENARIO_FILE": str(scenario)}
            browser_command = ["bash", "delivery_toolchain/e2e/run_product_e2e.sh", "--native-playwright-phase"]
        else:
            browser_env = {**web_env, "OPSBOARD_PORT": str(web_port), "ODP_API_PORT": str(api_port),
                "ODP_PLAYWRIGHT_API_HEALTH_URL": api_url + "/_synthetic/health", "ODP_PLAYWRIGHT_REUSE_EXISTING": "1",
                "ODP_NATIVE_BROWSER_SCENARIO_FILE": str(scenario)}
            browser_command = ["node", "node_modules/@playwright/test/cli.js", "test",
                "tests/e2e/operator-assisted-listing-intake.spec.ts", "tests/e2e/operator-network-assisted-intake.spec.ts",
                "tests/e2e/operator-assisted-listing-intake-a11y.spec.ts",
                "--grep", "canonical native:",
                "--workers=1", "--retries=0", "--trace=off", "--output", str(private_dir / "browser-results")]
        browser = launch(browser_command, browser_env, "browser")
        # Native5 keeps its original per-profile deadline. The full packet is
        # governed by the original product job's 45-minute boundary instead.
        _wait_for_browser_or_worker_failure(
            browser,
            worker_thread,
            worker_failed,
            timeout=None if product_browser_phase else 240,
            servers=(("api", api), ("web", web)),
            on_unexpected_exit=lambda kind, stage, detail: record_worker_failure(
                kind=kind,
                stage=stage,
                error_class=kind,
                detail=detail,
            ),
        )
        if worker_failures:
            write_worker_failure_report()
        browser_log_path = private_dir / "browser.log"
        browser_log = _redact(browser_log_path.read_text()) if browser_log_path.exists() else ""
        assert not worker_failures, json.dumps(worker_failures[0], sort_keys=True)
        assert browser.returncode == 0, browser_log[-12000:]
        assert metadata_counts["accepted"] > 0 and metadata_counts["rejected"] == 2
        reload = json.loads((private_dir / "native-receipt-reload.json").read_text())
        confirmation_actor = independent_reviewer if url_manual_capture is not None else ids["reviewer"]
        assert (reload["actor_id"], reload["tenant_id"]) == (confirmation_actor, ids["tenant"])
        assert reload["postCount"] == 1 and reload["whole_page_reload"] and reload["recovered_by_exact_GET"]
        assert reload["post_keys_seen"] == [reload["key"]]
        assert reload["storage_accessor_denial_gated"] and reload["storage_reference_preserved"]
        assert reload["storage_denial_uncaught_errors"] == 0 and reload["storage_recovery_POSTs"] == 0
        original = worker_bundle.assisted_intake_store.read_command_replay(ids["tenant"], confirmation_actor,
            "proposeCanonicalIdentity", reload["key"], reload["match_case_id"])
        assert original is not None and original[1] == reload["receipt"] and original[2] == 201
        recovered = reload["other_command_recoveries"]
        expected_variants = {"case-create", "case-append", "identity-review"} if append_property else set()
        assert {entry["variant"] for entry in recovered} == expected_variants
        assert len(recovered) == len(expected_variants)
        submissions = reload["submission_command_recoveries"]
        assert [entry["variant"] for entry in submissions] == (["url-submit", "manual-entry"] if credentials["url_manual"] else [])
        pure_manual = reload["pure_manual_command_recoveries"]
        assert [entry["variant"] for entry in pure_manual] == (["manual-submit", "manual-entry"] if credentials["pure_manual"] else [])
        for entry in [*submissions, *pure_manual]:
            assert (entry["actor_id"], entry["tenant_id"]) == (ids["reviewer"], ids["tenant"])
            assert entry["post_keys_seen"] == [entry["key"]] and entry["postCount"] == 1
            assert entry["whole_page_reload"] and entry["recovered_by_exact_GET"] and not entry["same_provider_receipt_before_reload"]
        if submissions:
            from apps.api.app.routes.canonical_intakes import (
                CanonicalIntakeAssistedEntryRequestReceipt,
            )
            from modules.listing.application.native_intake_assisted_entry_request import (
                NativeAssistedEntryRequestOwner,
            )
            from modules.listing.application.native_intake_pending_commands import (
                NativeIntakeCommandBudget,
            )
            from modules.listing.application.native_intake_requester_authority import (
                _current_native_requester_profile,
            )

            # URL recovery stays last: its pair is the one confirmed to READY below.
            for (submitted, manual), admissions in ((pure_manual, pure_manual_admissions), (submissions, url_admissions)):
                assert submitted["receipt"]["intake_id"] == submitted["intake_id"] == manual["intake_id"] == manual["receipt"]["intake_id"]
                saved = worker_bundle.assisted_intake_store.read_command_replay(
                    ids["tenant"], ids["reviewer"], "submitCanonicalIntake", submitted["key"])
                assert saved is not None and saved[1] == submitted["receipt"] and saved[2] == 201
                owner = NativeAssistedEntryRequestOwner(worker_bundle.canonical_identity_graph())
                with owner.graph.transaction(ids["tenant"]):
                    before = NativeIntakeCommandBudget(owner.source.source)
                    row = owner.graph._one("SELECT * FROM intake.intakes WHERE tenant_id=? AND intake_id=?",
                        (ids["tenant"], manual["intake_id"]))
                    principal = _current_native_requester_profile(owner.engine, ids["reviewer"], row, before=before)
                    readback = owner.read_receipt(principal, manual["intake_id"], manual["key"], before=before)
                    assert readback is not None and set(readback) == set(manual["receipt"])
                    assert CanonicalIntakeAssistedEntryRequestReceipt.model_validate(readback).model_dump(mode="json") == manual["receipt"]
                assert len(admissions) == 4 and len({entry["job_id"] for entry in admissions}) == 4
                assert all(worker_bundle.job_queue.get(entry["job_id"]).status == JobStatus.SUCCEEDED for entry in admissions)
        for entry in recovered:
            is_review = entry["variant"] == "identity-review"
            actor = independent_reviewer if is_review else ids["reviewer"]
            operation = "reviewCanonicalIdentity" if is_review else "createCanonicalMatchCase"
            resource = entry["receipt"]["decision_id"] if is_review else parsed["intake_id"]
            assert (entry["actor_id"], entry["tenant_id"], entry["operation"], entry["resource_id"]) == (
                actor, ids["tenant"], operation, resource)
            assert entry["postCount"] == 1 and entry["whole_page_reload"] and entry["recovered_by_exact_GET"]
            assert entry["same_provider_receipt_before_reload"] is (entry["variant"] == "case-append" and append_receipt_probe)
            expected_keys = ([entry["key"], next(row["key"] for row in recovered if row["variant"] == "case-append")]
                if entry["variant"] == "case-create" else [entry["key"]])
            assert entry["post_keys_seen"] == expected_keys
            saved = worker_bundle.assisted_intake_store.read_command_replay(
                ids["tenant"], actor, operation, entry["key"], resource)
            assert saved is not None and saved[1] == entry["receipt"] and saved[2] == (200 if is_review else 201)
        initial_assignment = json.loads((private_dir / "native-initial-assignment.json").read_text())
        assert (initial_assignment["actor_id"], initial_assignment["assignee_id"], initial_assignment["tenant_id"]) == (
            ids["reviewer"], independent_reviewer, ids["tenant"])
        assert initial_assignment["actor_id"] != initial_assignment["assignee_id"]
        assert initial_assignment["assign_PUT_count"] == 1 and initial_assignment["whole_page_reload"]
        assert initial_assignment["recovered_by_exact_GET"] and initial_assignment["reopened_claimed"]
        assert initial_assignment["non_assignee_claim_status"] == 403
        assert assignment_controls == list(assignment_control_phases)
        assert [entry["kind"] for entry in initial_assignment["revocations"]] == ["target", "actor"]
        for denied in initial_assignment["revocations"]:
            assert denied["status"] == 403 and denied["directory_rechecked"] and denied["workflow_unchanged"]
            assert worker_bundle.assisted_intake_store.read_command_replay(ids["tenant"], ids["reviewer"],
                "assignIntake", denied["key"], initial_assignment["intake_id"]) is None
        for operation, actor, key, expected in (("assignIntake", ids["reviewer"], initial_assignment["assign_key"], initial_assignment["assigned"]),
                ("claimAssignment", independent_reviewer, initial_assignment["claim_key"], initial_assignment["claimed"])):
            resource = initial_assignment["intake_id"] if operation == "assignIntake" else initial_assignment["initial"]["assignment_id"]
            saved = worker_bundle.assisted_intake_store.read_command_replay(ids["tenant"], actor, operation, key, resource)
            assert saved is not None and saved[1] == expected and saved[2] == 200
        fresh_commands = [json.loads(path.read_text()) for path in sorted(private_dir.glob("native-url-command-*.json"))]
        # Original five URL submissions and two a11y positives; full130 also
        # exercises its original FindAreas caller in this same SQL lifetime.
        # Native5 does not select the shell spec; focus/Escape adds no command.
        expected_submissions = 8 if product_browser_phase else 7
        assert len(fresh_commands) == expected_submissions
        assert len({entry["key"] for entry in fresh_commands}) == expected_submissions
        assert len({entry["receipt"]["intake_id"] for entry in fresh_commands}) == expected_submissions
        with database.connect() as connection:
            for audit_job_id in deferred_fixture_audits:
                audit_job = worker_bundle.job_queue.get(audit_job_id)
                assert audit_job.status == JobStatus.SUCCEEDED
                assert connection.execute("SELECT worm_object_uri FROM audit.audit_events "
                    "WHERE tenant_id=%s AND audit_event_id=%s",
                    (ids["tenant"], audit_job.payload["audit_event_id"])).fetchone()[0]
            # Independently verify the actual browser-to-SQL graph. No worker
            # admission was requested for these submission-only URLs; SUBMITTED
            # is not successful policy/retrieval, a match outcome or READY.
            for url in credentials["fresh_urls"].values():
                rows = connection.execute("SELECT intake_id FROM intake.intakes WHERE tenant_id=%s AND original_url=%s",
                    (ids["tenant"], url)).fetchall()
                expected = [entry for entry in fresh_commands if entry["body"]["original_url"] == url]
                assert len(expected) == (2 if url == credentials["fresh_urls"]["duplicate"] else 1)
                assert {str(row[0]) for row in rows} == {entry["receipt"]["intake_id"] for entry in expected}
            for entry in fresh_commands:
                receipt, body, key = entry["receipt"], entry["body"], entry["key"]
                fresh_id = receipt["intake_id"]
                saved = worker_bundle.assisted_intake_store.read_command_replay(
                    ids["tenant"], ids["reviewer"], "submitCanonicalIntake", key)
                assert saved is not None and saved[1] == receipt and saved[2] == 201
                row = connection.execute("SELECT submitter_subject_id,processing_state,version,original_url,source_id,"
                    "source_policy_state,resolved_listing_id,canonical_url FROM intake.intakes WHERE tenant_id=%s AND intake_id=%s",
                    (ids["tenant"], fresh_id)).fetchone()
                assert tuple(map(str, row[:3])) == (ids["reviewer"], "SUBMITTED", "1")
                assert row[3] == body["original_url"] and all(value is None for value in row[4:])
                scope = connection.execute("SELECT brand_id,region_id,assigned_area_id,heat_zone_id FROM intake.intakes "
                    "WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], fresh_id)).fetchone()
                assert {key: str(value) if value is not None else None for key, value in zip(scope_keys, scope, strict=True)} == credentials["fresh_scope"]
                transitions = connection.execute("SELECT transition_id,from_state,to_state,actor_subject_id,"
                    "resulting_version FROM intake.intake_stage_transitions WHERE tenant_id=%s AND intake_id=%s",
                    (ids["tenant"], fresh_id)).fetchall()
                assert len(transitions) == 1
                assert tuple(map(str, transitions[0])) == (receipt["transition_id"], "None", "SUBMITTED", ids["reviewer"], "1")
                assignment, = connection.execute("SELECT assignment_id,status,version FROM workflow.assignments "
                    "WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], fresh_id)).fetchall()
                sla, = connection.execute("SELECT assignment_id,version FROM workflow.sla_instances "
                    "WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], fresh_id)).fetchall()
                if body["original_url"] != credentials["fresh_urls"]["replay"]:
                    assert assignment[1:] == ("UNASSIGNED", 1) and sla == (assignment[0], 1)
                else:
                    # Pause/resume and the initial assign's schedule resolution
                    # each advance the actual SLA; claim does not. The canonical
                    # Intake row still retains its independent version.
                    initial = initial_assignment["initial"]
                    assert initial_assignment["intake_id"] == fresh_id and str(assignment[0]) == initial["assignment_id"]
                    assert initial["intake_version"] == row[2] == 1 and initial["assignment_version"] in {1, 2}
                    assert sla == (assignment[0], 4) and assignment[1:] == ("CLAIMED", initial["assignment_version"] + 2), (sla, assignment, initial)
                    owner = connection.execute("SELECT owner_subject_id,owner_role,due_at FROM workflow.assignments "
                        "WHERE tenant_id=%s AND assignment_id=%s", (ids["tenant"], assignment[0])).fetchone()
                    assert str(owner[0]) == independent_reviewer and owner[1] == initial_assignment["owner_role"]
                    assert owner[2] == datetime.fromisoformat(initial["due_at"].replace("Z", "+00:00"))
                    history = connection.execute("SELECT permission,from_status,to_status,actor_subject_id,expected_version,resulting_version "
                        "FROM workflow.assignment_transitions WHERE tenant_id=%s AND assignment_id=%s "
                        "AND permission IN ('assignment.assign','assignment.claim') ORDER BY sequence_no",
                        (ids["tenant"], assignment[0])).fetchall()
                    assert len(history) == 2
                    assert tuple(map(str, history[0])) == ("assignment.assign", "UNASSIGNED", "ASSIGNED", ids["reviewer"],
                        str(initial["assignment_version"]), str(initial["assignment_version"] + 1))
                    assert tuple(map(str, history[1])) == ("assignment.claim", "ASSIGNED", "CLAIMED", independent_reviewer,
                        str(initial["assignment_version"] + 1), str(initial["assignment_version"] + 2))
                    assert [str(r[0]) for r in connection.execute("SELECT permission FROM workflow.sla_transitions "
                        "WHERE tenant_id=%s AND sla_instance_id=(SELECT sla_instance_id FROM workflow.sla_instances "
                        "WHERE tenant_id=%s AND intake_id=%s) ORDER BY sequence_no",
                        (ids["tenant"], ids["tenant"], fresh_id)).fetchall()] == ["sla.create", "sla.pause", "sla.resume", "sla.schedule_resolved"]
                    pause, = connection.execute("SELECT created_by,approved_by,expected_resume_at,resumed_at,version "
                        "FROM workflow.sla_pause_intervals WHERE tenant_id=%s AND sla_instance_id=(SELECT sla_instance_id "
                        "FROM workflow.sla_instances WHERE tenant_id=%s AND intake_id=%s)",
                        (ids["tenant"], ids["tenant"], fresh_id)).fetchall()
                    assert str(pause[0]) == ids["reviewer"] and pause[1] != pause[0]
                    assert pause[2] is not None and pause[3] is not None and pause[2] != pause[3] and pause[4] == 2
                for table in ("workflow.assignment_transitions", "workflow.sla_transitions"):
                    assert connection.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s AND correlation_id=%s",
                        (ids["tenant"], receipt["correlation_id"])).fetchone()[0] == 1
                audits = connection.execute("SELECT action,audit_event_id FROM audit.audit_events WHERE tenant_id=%s "
                    "AND correlation_id=%s AND action IN ('assignment.create','intake.create','sla.create')",
                    (ids["tenant"], receipt["correlation_id"])).fetchall()
                assert sorted(row[0] for row in audits) == ["assignment.create", "intake.create", "sla.create"]
                assert [str(row[1]) for row in audits if row[0] == "intake.create"] == [receipt["audit_event_id"]]
                events = connection.execute("SELECT event_type,event_id FROM workflow.outbox_events WHERE tenant_id=%s "
                    "AND correlation_id=%s", (ids["tenant"], receipt["correlation_id"])).fetchall()
                assert sorted(row[0] for row in events) == ["intake.submitted", "sla.state_changed"]
                assert [str(row[1]) for row in events if row[0] == "intake.submitted"] == [receipt["outbox_event_id"]]
                for table in ("workflow.jobs", "identity.match_cases", "intake.source_snapshots", "intake.parser_runs"):
                    column = "aggregate_id" if table == "workflow.jobs" else "intake_id"
                    assert connection.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s AND {column}=%s",
                        (ids["tenant"], fresh_id)).fetchone()[0] == 0
                assert connection.execute("SELECT count(*) FROM odp_runtime.durable_documents WHERE doc_id=%s AND "
                    "collection IN ('operator.assisted_intakes','assisted_intake.intakes')", (fresh_id,)).fetchone()[0] == 0
            # One existing policy proof for both specs. The five-policy case
            # uses distinct URLs/keys, never borrows the negative probe's receipt.
            policy_commands = [(policy, source["original_url"], policy_admissions[policy], "native-policy-")
                for policy, source in policy_sources.items() if policy in policy_admissions]
            if product_browser_phase:
                assert fetch_io.urls == [policy_sources["APPROVED_RETRIEVAL"]["original_url"] + "/FetchPolicy"]
                assert fetch_io.calls == ["gcs_bucket", "http_hop", "gcs_upload", "gcs_head", "gcs_download"]
                assert len(fetch_io.objects) == 1 and not fetch_io.deletes
                policy_commands.extend((policy, policy_sources[policy]["original_url"] + "/FetchPolicy", admissions,
                    "native-fetch-policy-") for policy, admissions in fetch_policy_admissions.items())
            for policy, original_url, admissions, prefix in policy_commands:
                source = policy_sources[policy]
                entry = json.loads((private_dir / (prefix + policy + ".json")).read_text())
                receipt, key, body = entry["receipt"], entry["key"], entry["body"]
                policy_id = receipt["intake_id"]
                assert body == {"intake_method": "URL", "original_url": original_url,
                    "scope": credentials["fresh_scope"], "reason": body["reason"]}
                assert len(body["reason"].strip()) >= 3
                saved = worker_bundle.assisted_intake_store.read_command_replay(
                    ids["tenant"], ids["reviewer"], "submitCanonicalIntake", key)
                assert saved is not None and saved[1] == receipt and saved[2] == 201
                assert receipt["processing_state"] == "SUBMITTED" and receipt["version"] == 1
                retrieved = policy == "APPROVED_RETRIEVAL"
                state = ("PARSING" if retrieved else "AWAITING_ASSISTED_ENTRY" if policy == "ASSISTED_ENTRY_ONLY"
                    else "AWAITING_SOURCE_AUTHORIZATION" if policy == "AUTH_REQUIRED" else "QUARANTINED")
                rows = connection.execute("SELECT intake_id,submitter_subject_id,processing_state,version,source_id,"
                    "source_policy_state,resolved_listing_id FROM intake.intakes WHERE tenant_id=%s AND original_url=%s",
                    (ids["tenant"], original_url)).fetchall()
                assert len(rows) == 1 and tuple(map(str, rows[0])) == (
                    policy_id, ids["reviewer"], state, "5" if retrieved else "4", source["source_id"], policy, "None")
                transitions = connection.execute("SELECT to_state,job_id,transition_id,source_snapshot_id FROM intake.intake_stage_transitions "
                    "WHERE tenant_id=%s AND intake_id=%s ORDER BY sequence_no", (ids["tenant"], policy_id)).fetchall()
                assert [row[0] for row in transitions] == ["SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY",
                    *(["RETRIEVING", "PARSING"] if retrieved else [state])]
                assert len(admissions) == (4 if retrieved else 3)
                assert [str(row[1]) for row in transitions[1:]] == [row["job_id"] for row in admissions]
                jobs = connection.execute("SELECT job_id,job_type,status,result FROM workflow.jobs "
                    "WHERE tenant_id=%s AND aggregate_id=%s ORDER BY created_at,job_id", (ids["tenant"], policy_id)).fetchall()
                assert [row[1] for row in jobs] == ["native-intake-start", "native-intake-identity", "native-intake-source-policy",
                    *(["native-intake-retrieval"] if retrieved else [])]
                for index, (job_id, _kind, status, result) in enumerate(jobs, 1):
                    assert status == "SUCCEEDED" and result["intake_id"] == policy_id
                    assert worker_bundle.job_queue.get(str(job_id)).status == JobStatus.SUCCEEDED
                    assert str(transitions[index][2]) == result["transition_id"]
                    assert connection.execute("SELECT count(*) FROM audit.audit_events WHERE tenant_id=%s AND audit_event_id=%s",
                        (ids["tenant"], result["audit_event_id"])).fetchone()[0] == 1
                    assert connection.execute("SELECT count(*) FROM workflow.outbox_events WHERE tenant_id=%s AND event_id=%s",
                        (ids["tenant"], result["outbox_event_id"])).fetchone()[0] == 1
                assert jobs[2][3]["policy_decision"]["effective_policy"] == policy
                assert jobs[2][3]["policy_decision"]["accepted_worker"] == "owned-native-browser-worker"
                snapshots = connection.execute("SELECT source_snapshot_id,source_id,capture_method,content_sha256,"
                    "byte_length,object_generation,captured_at,observed_at,raw_object_uri FROM intake.source_snapshots "
                    "WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], policy_id)).fetchall()
                assert len(snapshots) == int(retrieved)
                if retrieved:
                    journal = connection.execute("SELECT payload->'attempt_intents' FROM workflow.jobs "
                        "WHERE tenant_id=%s AND job_id=%s", (ids["tenant"], jobs[3][0])).fetchone()[0]
                    assert [intent["operation"] for intent in journal] == fetch_io.calls
                    assert all(intent["state"] == "FINISHED" and intent["attempt"] == 1
                        and intent["worker"] == "owned-native-browser-worker" for intent in journal)
                    snapshot = snapshots[0]
                    assert str(snapshot[0]) == jobs[3][3]["source_snapshot_id"] == str(transitions[4][3])
                    assert snapshot[1:6] == (source["source_id"], "SERVER_RETRIEVAL", sha256(RAW).hexdigest(), len(RAW), 7)
                    assert snapshot[6] is not None and snapshot[7] == snapshot[6]
                    object_key = snapshot[8].removeprefix("gs://" + BUCKET + "/")
                    assert fetch_io.objects[object_key] == (RAW, "text/html")
                    assert entry["observed"]["processing_evidence"]["items"][0]["metadata"]["source_snapshot_id"] == str(snapshot[0])
                    assert connection.execute("SELECT count(*) FROM workflow.outbox_events WHERE tenant_id=%s AND event_id=%s "
                        "AND event_type='snapshot.created'", (ids["tenant"], jobs[3][3]["snapshot_created_event_id"])).fetchone()[0] == 1
                else:
                    assert entry["observed"]["processing_evidence"]["items"] == []
                for table in ("intake.parser_runs", "identity.match_cases", "workflow.assignments", "workflow.sla_instances"):
                    count = connection.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s AND intake_id=%s",
                        (ids["tenant"], policy_id)).fetchone()[0]
                    assert count == (1 if table in {"workflow.assignments", "workflow.sla_instances"} else 0)
                assert connection.execute("SELECT count(*) FROM odp_runtime.durable_documents WHERE doc_id=%s AND "
                    "collection IN ('operator.assisted_intakes','assisted_intake.intakes')", (policy_id,)).fetchone()[0] == 0
            if pure_manual:
                # The browser's explicit source selected this one Intake; no URL
                # was invented and assisted entry stayed on the same identity.
                # It stops before parsing: no parser release exists for it here.
                creation, entry = pure_manual
                source, fields = credentials["pure_manual"]["source_id"], credentials["pure_manual"]["fields"]
                assert creation["body"]["source_id"] == source and "original_url" not in creation["body"]
                row, = connection.execute("SELECT intake_id,intake_method,submitter_subject_id,processing_state,source_policy_state,"
                    "original_url,canonical_url,canonical_url_sha256,resolved_listing_id FROM intake.intakes "
                    "WHERE tenant_id=%s AND source_id=%s", (ids["tenant"], source)).fetchall()
                manual_id = creation["intake_id"]
                assert tuple(map(str, row[:5])) == (manual_id, "MANUAL", ids["reviewer"], "PARSING", "ASSISTED_ENTRY_ONLY")
                assert row[5:] == (None, None, None, None)
                assert [item[0] for item in connection.execute("SELECT to_state FROM intake.intake_stage_transitions "
                    "WHERE tenant_id=%s AND intake_id=%s ORDER BY sequence_no", (ids["tenant"], manual_id)).fetchall()] == [
                    "SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY", "AWAITING_ASSISTED_ENTRY", "PARSING"]
                snapshot, = connection.execute("SELECT source_snapshot_id,source_id,capture_method FROM intake.source_snapshots "
                    "WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], manual_id)).fetchall()
                assert snapshot[1:] == (source, "MANUAL_ENTRY")
                corrections = connection.execute("SELECT correction_id,field_path,corrected_value,source_snapshot_id,proposed_by "
                    "FROM intake.human_corrections WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], manual_id)).fetchall()
                assert sorted(str(item[0]) for item in corrections) == sorted(entry["receipt"]["correction_ids"])
                assert {item[1]: item[2] for item in corrections} == fields
                assert all(item[3] == snapshot[0] and str(item[4]) == ids["reviewer"] for item in corrections)
                for recovery, action in ((creation, "intake.create"), (entry, "intake.assisted_entry_requested.v1")):
                    assert [str(item[0]) for item in connection.execute("SELECT audit_event_id FROM audit.audit_events "
                        "WHERE tenant_id=%s AND resource_type='intake' AND resource_id=%s AND actor_subject_id=%s AND action=%s",
                        (ids["tenant"], manual_id, ids["reviewer"], action)).fetchall()] == [recovery["receipt"]["audit_event_id"]]
                for table in ("identity.match_cases", "intake.parser_runs"):
                    assert connection.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s AND intake_id=%s",
                        (ids["tenant"], manual_id)).fetchone()[0] == 0
            confirmed_intake = submitted["intake_id"] if submissions else parsed["intake_id"]
            if submissions:
                new_intake = submitted["intake_id"]
                assert new_intake != parsed["intake_id"]
                assert len(url_parser_admissions) == len(url_matches) == 1
                parser_admission, proposal = url_parser_admissions[0], url_matches[0]
                assert parser_admission["intake_id"] == proposal["intake_id"] == new_intake
                assert proposal["match_case_id"] == reload["match_case_id"]
                assert parser_admission["parser_release_id"] == url_manual_parser_release
                assert worker_bundle.job_queue.get(parser_admission["job_id"]).status == JobStatus.SUCCEEDED
                assert connection.execute("SELECT count(*) FROM intake.intakes WHERE tenant_id=%s AND original_url=%s",
                    (ids["tenant"], credentials["url_manual"]["original_url"])).fetchone()[0] == 1
                assert connection.execute("SELECT processing_state FROM intake.intakes WHERE tenant_id=%s AND intake_id=%s",
                    (ids["tenant"], new_intake)).fetchone()[0] == "READY"
                transitions = connection.execute("SELECT to_state FROM intake.intake_stage_transitions "
                    "WHERE tenant_id=%s AND intake_id=%s ORDER BY sequence_no", (ids["tenant"], new_intake)).fetchall()
                assert [row[0] for row in transitions] == ["SUBMITTED", "CHECKING_IDENTITY", "CHECKING_SOURCE_POLICY",
                    "AWAITING_ASSISTED_ENTRY", "PARSING", "MATCHING", "READY"]
                run, = connection.execute("SELECT parser_run_id,source_snapshot_id,parser_release_id,status,normalized_payload "
                    "FROM intake.parser_runs WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], new_intake)).fetchall()
                assert tuple(map(str, run[:4])) == (parser_admission["parser_run_id"],
                    parser_admission["source_snapshot_id"], url_manual_parser_release, "SUCCEEDED")
                parser_result = connection.execute("SELECT status,result FROM workflow.jobs WHERE tenant_id=%s AND job_id=%s",
                    (ids["tenant"], parser_admission["job_id"])).fetchone()
                assert parser_result[0] == "SUCCEEDED" and parser_result[1]["intake_id"] == new_intake
                assert run[4] == credentials["url_manual"]["fields"]
                for table, column, key in (("audit.audit_events", "audit_event_id", "audit_event_id"),
                        ("workflow.outbox_events", "event_id", "outbox_event_id")):
                    assert connection.execute(f"SELECT count(*) FROM {table} WHERE tenant_id=%s AND {column}=%s",
                        (ids["tenant"], parser_result[1][key])).fetchone()[0] == 1
                assert connection.execute("SELECT processing_state FROM intake.intakes WHERE tenant_id=%s AND intake_id=%s",
                    (ids["tenant"], parsed["intake_id"])).fetchone()[0] == "MATCHING"
                assert connection.execute("SELECT count(*) FROM identity.match_decisions d JOIN identity.match_cases c "
                    "ON c.match_case_id=d.match_case_id WHERE c.tenant_id=%s AND c.intake_id=%s",
                    (ids["tenant"], parsed["intake_id"])).fetchone()[0] == 0
                jobs = connection.execute("SELECT job_id,status FROM workflow.jobs WHERE tenant_id=%s "
                    "AND aggregate_id IN (%s,%s) AND job_type IN "
                    "('native-intake-start','native-intake-identity','native-intake-source-policy','native-intake-assisted-entry')",
                    (ids["tenant"], new_intake, manual["receipt"]["request_id"])).fetchall()
                assert {str(row[0]) for row in jobs} == {entry["job_id"] for entry in url_admissions}
                assert all(row[1] == "SUCCEEDED" for row in jobs)
                assert connection.execute("SELECT count(*) FROM workflow.outbox_events WHERE tenant_id=%s "
                    "AND aggregate_type='intake' AND aggregate_id=%s AND event_type='intake.submitted'",
                    (ids["tenant"], new_intake)).fetchone()[0] == 1
                assert connection.execute("SELECT count(*) FROM workflow.outbox_events WHERE tenant_id=%s "
                    "AND aggregate_type='intake_assisted_entry' AND event_type='intake.assisted_entry_requested' "
                    "AND payload->'payload'->>'intake_id'=%s", (ids["tenant"], new_intake)).fetchone()[0] == 1
                for entry, action in [(submitted, "intake.create"), (manual, "intake.assisted_entry_requested.v1")]:
                    audits = connection.execute("SELECT audit_event_id FROM audit.audit_events WHERE tenant_id=%s "
                        "AND resource_type='intake' AND resource_id=%s AND actor_subject_id=%s AND action=%s",
                        (ids["tenant"], new_intake, ids["reviewer"], action)).fetchall()
                    assert [str(row[0]) for row in audits] == [entry["receipt"]["audit_event_id"]]
                snapshots = connection.execute("SELECT source_snapshot_id,capture_method FROM intake.source_snapshots "
                    "WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], new_intake)).fetchall()
                assert len(snapshots) == 1 and snapshots[0][1] == "MANUAL_ENTRY"
                assert snapshots[0][0] == run[1]
                proposals = connection.execute("SELECT correction_id,field_path,corrected_value,status,source_snapshot_id,proposed_by,"
                    "reviewed_by,parser_run_id,listing_id FROM intake.human_corrections "
                    "WHERE tenant_id=%s AND intake_id=%s", (ids["tenant"], new_intake)).fetchall()
                assert sorted(str(row[0]) for row in proposals) == sorted(manual["receipt"]["correction_ids"])
                assert {row[1]: row[2] for row in proposals} == credentials["url_manual"]["fields"]
                assert all(row[3] == "APPLIED" and row[4] == snapshots[0][0] and str(row[5]) == ids["reviewer"]
                    and str(row[6]) == confirmation_actor and str(row[7]) == parser_admission["parser_run_id"]
                    for row in proposals)
            for entry in recovered:
                assert connection.execute("SELECT count(*) FROM audit.audit_events "
                    "WHERE tenant_id=%s AND audit_event_id=%s",
                    (ids["tenant"], entry["receipt"]["audit_event_id"])).fetchone()[0] == 1
                if entry["variant"] == "identity-review":
                    assert entry["receipt"]["review_audit_event_id"] is not None
                    assert connection.execute("SELECT count(*) FROM audit.audit_events "
                        "WHERE tenant_id=%s AND audit_event_id=%s",
                        (ids["tenant"], entry["receipt"]["review_audit_event_id"])).fetchone()[0] == 1
                    jobs = connection.execute("SELECT job_id FROM workflow.jobs WHERE tenant_id=%s "
                        "AND job_type='identity-execution' AND aggregate_type='identity_decision' AND aggregate_id=%s",
                        (ids["tenant"], entry["receipt"]["decision_id"])).fetchall()
                    assert [str(row[0]) for row in jobs] == [entry["receipt"]["job_id"]]
                    reviews = connection.execute("SELECT audit_event_id FROM audit.audit_events WHERE tenant_id=%s "
                        "AND resource_type='identity_decision' AND resource_id=%s AND actor_subject_id=%s "
                        "AND service_principal IS NULL AND action='identity.decision_approved.v1' AND result='SUCCEEDED'",
                        (ids["tenant"], entry["receipt"]["decision_id"], independent_reviewer)).fetchall()
                    assert [str(row[0]) for row in reviews] == [entry["receipt"]["review_audit_event_id"]]
                else:
                    for candidate_id in entry["receipt"]["candidate_ids"]:
                        assert connection.execute("SELECT count(*) FROM identity.match_candidates "
                            "WHERE tenant_id=%s AND match_case_id=%s AND match_candidate_id=%s",
                            (ids["tenant"], entry["receipt"]["match_case_id"], candidate_id)).fetchone()[0] == 1
            assert connection.execute("SELECT count(*) FROM identity.match_decisions d JOIN identity.match_cases c "
                "ON c.match_case_id=d.match_case_id WHERE d.tenant_id=%s AND d.match_decision_id=%s "
                "AND d.proposer_subject_id=%s AND c.intake_id=%s AND d.status='EXECUTED'",
                (ids["tenant"], reload["receipt"]["decision_id"], confirmation_actor, confirmed_intake)).fetchone()[0] == 1
            assert connection.execute("SELECT count(*) FROM workflow.jobs WHERE tenant_id=%s AND job_id=%s",
                (ids["tenant"], reload["receipt"]["job_id"])).fetchone()[0] == 1
            sessions = connection.execute("SELECT count(*) FROM identity.sessions WHERE account_id=%s AND revoked_at IS NULL",
                (ids["reviewer"],)).fetchone()[0]
            result = connection.execute("SELECT processing_state,resolved_listing_id FROM intake.intakes WHERE intake_id=%s",
                (confirmed_intake,)).fetchone()
            assert sessions > 0 and result[0] == "READY" and result[1]
            if submissions:
                assert all(row[8] == result[1] for row in proposals)
                effective = connection.execute("SELECT r.effective_values FROM expansion.listings l "
                    "JOIN expansion.listing_revisions r ON r.tenant_id=l.tenant_id "
                    "AND r.listing_revision_id=l.current_revision_id WHERE l.tenant_id=%s AND l.listing_id=%s",
                    (ids["tenant"], str(result[1]))).fetchone()[0]
                assert effective == run[4] == credentials["url_manual"]["fields"]
            regions = connection.execute("SELECT region_ids FROM identity.account_scopes WHERE account_id=%s",
                (ids["reviewer"],)).fetchone()[0]
            assert regions == ([manager_region_id] if manager_region_id else [])
            property_region = connection.execute("SELECT p.region_id FROM expansion.listings l "
                "JOIN identity.properties p ON p.tenant_id=l.tenant_id AND p.property_id=l.property_id "
                "WHERE l.tenant_id=%s AND l.listing_id=%s", (ids["tenant"], str(result[1]))).fetchone()[0]
            assert (str(property_region) if property_region is not None else None) == manager_region_id
            reviewer_sessions = 0
            if independent_reviewer:
                reviewer_sessions = connection.execute("SELECT count(*) FROM identity.sessions WHERE account_id=%s AND revoked_at IS NULL",
                    (independent_reviewer,)).fetchone()[0]
                assert reviewer_sessions > 0
            if append_property:
                graph_decision = connection.execute("SELECT d.proposer_subject_id,d.reviewer_subject_id,d.status "
                    "FROM identity.match_decisions d JOIN identity.match_cases c ON c.match_case_id=d.match_case_id "
                    "WHERE c.tenant_id=%s AND c.intake_id=%s AND d.decision_type='MERGE'",
                    (ids["tenant"], parsed["intake_id"])).fetchone()
                assert graph_decision and tuple(map(str, graph_decision)) == (ids["reviewer"], independent_reviewer, "EXECUTED")
                candidates = connection.execute("SELECT confidence,evidence FROM identity.match_candidates "
                    "WHERE tenant_id=%s AND match_case_id=(SELECT match_case_id FROM identity.match_cases "
                    "WHERE tenant_id=%s AND intake_id=%s) ORDER BY rank",
                    (ids["tenant"], ids["tenant"], parsed["intake_id"])).fetchall()
                assert [str(row[0]) for row in candidates] == ["0.7500", "0.7500", "0.3750"]
                assert candidates[-1][1]["manual_context"] == {"case_version": 3, "added_by": ids["reviewer"]}
                assert connection.execute("SELECT count(*) FROM identity.match_cases WHERE tenant_id=%s AND intake_id=%s",
                    (ids["tenant"], parsed["intake_id"])).fetchone()[0] == 1
                assert connection.execute("SELECT count(*) FROM audit.audit_events WHERE tenant_id=%s "
                    "AND action='match.manual_context_added.v1'", (ids["tenant"],)).fetchone()[0] == 1
        # The worker kept running during reconciliation. Stop it here so that a
        # late exit or failed job is part of this result, not lost in cleanup.
        stop.set()
        worker_thread.join(timeout=10)
        assert not worker_thread.is_alive(), "Owned browser worker did not stop"
        assert not worker_failures, json.dumps(worker_failures[0], sort_keys=True)
        evidence = {"scope": SCOPE, "web_mode": "production", "api_auth": "actual-local-JWT-SQL-identity",
            "service_identity_transport": "isolated-loopback-metadata-emulator", "cloud_run_iam_verified": False,
            "metadata_requests": dict(metadata_counts),
            "browser_returncode": browser.returncode, "active_real_sessions": sessions,
            "committed_response_lost_whole_reload": reload,
            "resolved_listing_id": str(result[1]), "worker_errors": worker_errors, "manager_region_id": manager_region_id,
            "independent_reviewer_id": independent_reviewer, "real_reviewer_sessions": reviewer_sessions,
            "initial_assignment": initial_assignment,
            "manual_context_appended": bool(append_property),
            "new_url_manual_admissions": url_admissions,
            "pure_manual_admissions": pure_manual_admissions,
            "new_url_parser_admissions": url_parser_admissions,
            "new_url_matches": url_matches,
            "confirmed_intake_id": confirmed_intake,
            "fresh_policy_admissions": policy_admissions,
            "fresh_url_submissions": [{"intake_id": entry["receipt"]["intake_id"], "processing_state": "SUBMITTED",
                "key": entry["key"]} for entry in fresh_commands],
            "private_artifacts": str(private_dir)}
        if destination := os.environ.get("ODP_NATIVE_VERIFICATION_RESULT_FILE"):
            write_native_verification_result(evidence, destination=destination,
                profile="URL_MANUAL" if url_manual_capture is not None else None)
        return evidence
    except BaseException:
        if worker_failures:
            write_worker_failure_report()
        for label in ("api", "web", "browser"):
            log = private_dir / (label + ".log")
            if log.exists():
                print(label + " diagnostics:\n" + _redact(log.read_text()[-6000:]))
        raise
    finally:
        stop.set()
        if worker_thread:
            worker_thread.join(timeout=10)
        if worker_bundle:
            worker_bundle.engine.close()
        for process in reversed(processes):
            _terminate_process_group(process)
        for stream in streams:
            stream.close()
        if metadata_server:
            if metadata_thread and metadata_thread.is_alive():
                metadata_server.shutdown()
            metadata_server.server_close()
        if metadata_thread and metadata_thread.is_alive():
            metadata_thread.join(timeout=5)
        assert worker_thread is None or not worker_thread.is_alive(), "Owned browser worker did not stop"
        assert metadata_thread is None or not metadata_thread.is_alive(), "Owned metadata transport did not stop"


INTAKE_JOB_TYPE = "assisted-listing-intake"


def claim_linked_intake_job(bundle, job_id, *, worker_id="isolated-intake-test"):
    """Claim one queued intake job through the real queue so attempts > 0."""
    from tests.support.listing_search_integration import execute_claimed_listing_search

    for _ in range(100):
        claimed = bundle.job_queue.claim_next(worker_id=worker_id)
        assert claimed is not None
        if claimed.job_id == job_id:
            assert claimed.attempts > 0 and claimed.status == JobStatus.RUNNING
            return claimed
        if execute_claimed_listing_search(bundle, claimed):
            continue
        assert claimed.job_type in AUDIT_DELIVERY_JOB_TYPES, (
            f"Unexpected queued job {claimed.job_id} of type {claimed.job_type}"
        )
    raise AssertionError(f"Intake job {job_id} was not claimable")


def enqueue_linked_intake_job(bundle, record, *, actor_key):
    """Queue the retrieval job of one retained submission and record its id on the case.

    The payload names the same case and tenant, which the retry command checks.
    Call it inside the transaction that saves ``record``.
    """
    job, created = bundle.job_queue.enqueue(JobRequest(
        job_type=INTAKE_JOB_TYPE, payload={
            "intake_id": record["id"], "url": record["originalUrl"], "tenant_id": record["tenantId"],
            "heat_zone_id": record["heatZoneId"], "actor_role_id": Role.SITE_REVIEWER.value,
            "actor_name": record["submittedBy"],
        }, idempotency_key="intake-submit:" + sha256(f"{record['tenantId']}:{actor_key}".encode()).hexdigest(),
    ), correlation_id=record["correlationId"])
    assert created
    record["jobId"] = job.job_id
    return job


def intake_retry_evidence(bundle, intake_id):
    """Read one case, every retrieval job naming it and its retry receipts from PostgreSQL.

    The jobs are found by the case they name, not by the case's own ``jobId``,
    so a second queued job would show. This is not the promotion's SiteScore job.
    """
    store = bundle.assisted_intake_store
    store.refresh(TENANT)
    case = store.intakes[intake_id]
    presentation = case["operator_presentation"]
    receipts = [record.response for record in bundle.operator_intake_repository_for_tenant(TENANT).list_idempotency_records()
                if record.action == "retry_intake" and record.response["id"] == intake_id]
    jobs = bundle.engine.query(
        "SELECT job_id,status,delivery_state,attempts,version FROM durable_jobs "
        "WHERE job_type=? AND payload_json ->> 'intake_id'=? AND payload_json ->> 'tenant_id'=? ORDER BY job_id",
        (INTAKE_JOB_TYPE, intake_id, TENANT))
    return {
        "stage": case["state"], "version": case["version"], "job_id": presentation.get("jobId"),
        "jobs": [dict(row) for row in jobs],
        "retry_audits": [event["metadata"] for event in presentation["auditEvents"] if event["action"] == "intake.retry"],
        "retry_receipts": [{"job_id": receipt.get("jobId"), "stage": receipt["stage"], "version": receipt["version"]}
                           for receipt in receipts],
    }


def ready_scenario(database_url, bundle, client, *,
        retained_history: RetainedBrowserHistory | None = None):
    # The no-body control retains its original ready scenario. Explicit history
    # variants stop before the original UI correction/decision/recovery commands.
    # These fixtures attest neither fresh source policy nor successful retrieval.
    if retained_history not in (None, "assisted-entry-only", "possible-match", "retrieval-timeout", "revision", "auth-required", "policy-unknown", "linked-retrieval-failure"):
        raise ValueError("Unknown retained browser history")
    scenario_id = str(uuid4())
    source_id = "synthetic-browser-" + scenario_id
    # Explicit retained Operator history, not a fresh HTTP command or native
    # submission. The existing bridge initializes its workflow in the same SQL
    # transaction; correction and resolution below remain actual API commands.
    repository = OperatorIntakeWorkflowRepository(
        bundle.assisted_intake_store, bundle.operator_intake_repository_for_tenant(TENANT),
        TENANT, bundle.assisted_intake_workflow_policy,
    )
    iid, correlation_id = str(uuid4()), str(uuid4())
    submitted_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    url = "https://rent.591.com.tw/browser-" + scenario_id
    history = {}
    linked_job = retained_history == "linked-retrieval-failure"
    if retained_history in {"possible-match", "revision", "retrieval-timeout", "linked-retrieval-failure"}:
        from modules.external_data.application.assisted_intake import SOURCE_REGISTRY

        # Preserve these original synthetic records' recorded retrieval policy
        # for the legacy stepper. This is historical presentation only: no
        # current source registry, grant or captured evidence is created.
        policy = next(source for source in SOURCE_REGISTRY if source.domain == "synthetic.example")
        url = "https://" + policy.canonical_host + "/retained-" + scenario_id
        history.update(policy=policy.policy, policyLabel="已核准擷取", policyReason=policy.policy_reason)
        if linked_job:
            # A submission with a retrieval job records the source of its own policy.
            history["sourceId"] = policy.source_id
    listing_id = None
    target_seed = None
    if retained_history in {"possible-match", "revision"}:
        from modules.external_data.application.assisted_intake import (
            RETRIEVAL_CORPUS,
            MatchResult,
            MatchSignal,
            parse_snapshot,
        )

        # Reuse the existing explicit synthetic archive's field layout, without
        # calling retrieve(), storing a raw capture or producing a parser run.
        # The comparison target is an actual tenant Listing, not a UI stub.
        revision = retained_history == "revision"
        parsed = parse_snapshot(RETRIEVAL_CORPUS["https://www.synthetic.example/detail-88520242.html"
            if revision else "https://www.synthetic.example/detail-99310418.html"])
        listing_id = str(uuid4())
        listing = Listing(listing_id=listing_id,
            source_listing_id=parsed["providerListingId"]["normalizedValue"] if revision else "retained-target-" + scenario_id,
            source_id=source_id, address_id=str(uuid4()), listing_status="watching",
            rent_amount=58000 if revision else 53000, area_ping=18 if revision else 22, floor="1F")
        address = AddressLocation(address_id=listing.address_id,
            raw_address=parsed["address"]["sourceValue"] if revision else "新北市板橋區府中路 52 號 1F",
            normalized_address=parsed["address"]["normalizedValue"] if revision else "新北市板橋區府中路 52 號 1F")
        target_seed = (listing, address, ListingDedupKey(
            source_id=source_id, source_listing_id=listing.source_listing_id,
            normalized_address=address.normalized_address, rent_amount=listing.rent_amount, area_ping=listing.area_ping))
        history.update({
            "stage": "READY" if revision else "NEEDS_REVIEW",
            "parsedFields": parsed,
            "matchResult": MatchResult("REVISION" if revision else "POSSIBLE_MATCH", 0.95 if revision else 0.55, listing_id, (
                MatchSignal("normalizedAddress", "正規化地址", True, "Explicit retained synthetic comparison"),
                MatchSignal("rent", "租金", False, "Retained commercial revision compared with actual target") if revision else
                MatchSignal("floor", "樓層", False, "Retained 2F submission compared with actual 1F target"),
            ), "Explicit retained synthetic match history; no retrieval or parser run is attested.").to_dict(),
        })
    elif retained_history == "auth-required":
        from modules.external_data.application.assisted_intake import SOURCE_REGISTRY

        policy = next(source for source in SOURCE_REGISTRY if source.policy == "AUTH_REQUIRED")
        url = "https://" + policy.canonical_host + "/detail/" + scenario_id
        listing_id = str(uuid4())
        # A real comparison Listing for the subsequent human correction. No
        # provider identity or retrieved evidence is assigned to this Intake.
        listing = Listing(listing_id=listing_id, source_listing_id="retained-target-" + scenario_id,
            source_id=source_id, address_id=str(uuid4()), listing_status="watching",
            rent_amount=55000, area_ping=18, floor="1F")
        address = AddressLocation(address_id=listing.address_id,
            raw_address="台北市信義區松仁路 96 號 1F", normalized_address="台北市信義區松仁路 96 號 1F")
        target_seed = (listing, address, ListingDedupKey(source_id=source_id,
            source_listing_id=listing.source_listing_id, normalized_address=address.normalized_address,
            rent_amount=listing.rent_amount, area_ping=listing.area_ping))
        history = {"policy": policy.policy, "policyLabel": "需授權帳號", "policyReason": policy.policy_reason}
    elif retained_history == "policy-unknown":
        from modules.external_data.application.assisted_intake import MatchResult

        url = "https://unknown-house.example.tw/retained-" + scenario_id
        reason = "Explicit retained governance finding: no approved source-use policy; no retrieval is attested."
        history = {"stage": "QUARANTINED", "policy": "POLICY_UNKNOWN", "policyLabel": "政策未知",
            "policyReason": reason, "matchResult": MatchResult("QUARANTINED", 0.0, None, (), reason).to_dict()}
    elif retained_history in {"retrieval-timeout", "linked-retrieval-failure"}:
        from modules.external_data.application.assisted_intake import RETRIEVAL_CORPUS

        failure = RETRIEVAL_CORPUS["https://www.synthetic.example/detail-50000001.html"].failure
        assert failure is not None
        history.update(stage="FAILED", failure=failure.to_dict())
    with repository.transaction():
        if target_seed:
            bundle.listing_repository_for_tenant(TENANT).save_listing(*target_seed)
        record = {
            "id": iid, "tenantId": TENANT, "intakeMethod": "URL",
            "originalUrl": url, "canonicalUrl": url, "heatZoneId": None,
            "submitter": MANAGER, "submittedBy": MANAGER, "owner": MANAGER,
            "submittedAt": submitted_at, "updatedAt": submitted_at, "lastObservedAt": None,
            "stage": "AWAITING_ASSISTED_ENTRY", "version": 1,
            "sourceId": source_id, "policy": "ASSISTED_ENTRY_ONLY",
            "policyLabel": "僅人工補錄", "policyReason": SCOPE,
            "correlationId": correlation_id, "parsedFields": {}, "matchResult": None,
            "rawSnapshot": None, "snapshotId": None, "capturedAt": None,
            "parserVersion": None, "auditEvents": [], **history,
        }
        if linked_job:
            # Claim the queued job first so the failed state reflects a real
            # attempt (attempts > 0) before the retry resets attempts to 0.
            job = enqueue_linked_intake_job(bundle, record, actor_key=scenario_id)
            claimed = claim_linked_intake_job(bundle, job.job_id, worker_id="synthetic-browser-retained-failure")
            assert claimed.job_id == job.job_id and claimed.attempts > 0
            bundle.job_queue.update_status(
                claimed.job_id,
                JobStatus.FAILED,
                delivery_state=JobDeliveryState.DEAD_LETTER,
                expected_version=claimed.version,
                fence_token=claimed.fence_token,
                expected_status=JobStatus.RUNNING,
                error_message=history["failure"]["summary"],
            )
            failed_job = bundle.job_queue.get(job.job_id)
            assert failed_job is not None and failed_job.job_id == job.job_id
            assert failed_job.status == JobStatus.FAILED
            assert failed_job.delivery_state == JobDeliveryState.DEAD_LETTER
            assert failed_job.attempts > 0
        repository.save_intake(record)
    base = "/api/v1/operator/network-listings/intake"
    retained = client.get(f"{base}/{iid}", headers=headers())
    assert retained.status_code == 200, retained.text
    initial = retained.json()
    assert initial["stage"] == history.get("stage", "AWAITING_ASSISTED_ENTRY")
    assert initial["assignmentId"] and initial["slaInstanceId"]
    case = {"scope": SCOPE, "scenario_id": scenario_id, "intake_id": iid,
            "listing_id": listing_id, "original_url": url,
            "tenant_id": TENANT, "proposer_id": MANAGER, "reviewer_id": APPROVER}
    if retained_history is not None:
        return case

    listing_id, snapshot_id = str(uuid4()), str(uuid4())
    captured = datetime.now(UTC) - timedelta(minutes=10)
    listing = Listing(listing_id=listing_id, source_listing_id=scenario_id, source_id=source_id,
                      address_id=str(uuid4()), listing_status="watching", rent_amount=54000,
                      area_ping=22, floor="1F", frontage_m=5, confidence=0.9, snapshot_id=snapshot_id)
    for name, value in {"property_id": str(uuid4()), "listing_obs_id": str(uuid4()),
                        "prior_90d_cell_net_revenue": 1_800_000.0, "prior_90d_cell_transaction_count": 720,
                        "prior_90d_cell_store_count": 4, "feature_snapshot_time": captured,
                        "hard_rule_failures": []}.items():
        object.__setattr__(listing, name, value)
    address = AddressLocation(address_id=listing.address_id, raw_address="Synthetic browser measured address",
                              normalized_address="Synthetic browser measured address", latitude=25.033964,
                              longitude=121.564468, geocode_confidence=0.95, h3_res_9="8929a1d4d67ffff")
    bundle.listing_repository_for_tenant(TENANT).save_listing(listing, address, ListingDedupKey(
        source_id=source_id, source_listing_id=scenario_id, normalized_address=address.normalized_address,
        rent_amount=listing.rent_amount, area_ping=listing.area_ping))
    corrected = client.post(f"{base}/{iid}/correct", json={"fields": {"floor": "1F"}, "reason": SCOPE,
                            "riskSummary": "Explicit synthetic measured input", "riskAcknowledged": True}, headers=headers())
    assert corrected.status_code == 200, corrected.text
    decided = client.post(f"{base}/{iid}/decide", json={"action": "revise", "targetListingId": listing_id,
                          "reason": SCOPE, "riskSummary": "Synthetic local integration", "riskAcknowledged": True},
                          headers={**headers(APPROVER), "If-Match": f'W/"{corrected.json()["version"]}"'})
    assert decided.status_code == 200, decided.text
    resolved = decided.json()
    assert resolved["stage"] == "READY" and resolved["version"] == 3
    assert resolved["matchResult"]["targetListingId"] == listing_id
    assert resolved["submittedBy"] == MANAGER
    assert resolved["assignmentId"] == initial["assignmentId"]
    assert resolved["slaInstanceId"] == initial["slaInstanceId"]
    store = bundle.assisted_intake_store
    store.refresh(TENANT)
    with psycopg.connect(database_url) as conn:
        conn.execute("INSERT INTO intake.source_registry(source_id,display_name,allowed_hosts,canonicalization_rule_version,"
                     "retrieval_mode,policy_owner_subject_id,legal_approval_ref,license_approval_ref,review_expires_at,kill_switch,production_enabled) "
                     "VALUES(%s,%s,ARRAY['example.invalid'],'synthetic-v1','ASSISTED_ENTRY_ONLY',%s,%s,%s,%s,false,true)",
                     (source_id, SCOPE, APPROVER, "synthetic-legal:" + scenario_id, "synthetic-license:" + scenario_id, datetime.now(UTC) + timedelta(days=1)))
        conn.execute("INSERT INTO intake.intakes(intake_id,tenant_id,submitter_subject_id,intake_method,source_id,source_policy_state,processing_state,correlation_id) "
                     "VALUES(%s,%s,%s,'MANUAL',%s,'ASSISTED_ENTRY_ONLY','READY',%s)",
                     (iid, TENANT, MANAGER, source_id, store.intakes[iid]["correlation_id"]))
        conn.execute("INSERT INTO intake.source_snapshots(source_snapshot_id,tenant_id,intake_id,source_id,raw_object_uri,content_sha256,media_type,byte_length,"
                     "captured_at,observed_at,capture_method,retention_class,encryption_key_ref) "
                     "VALUES(%s,%s,%s,%s,%s,%s,'application/json',2,%s,%s,'MANUAL_ENTRY','BUSINESS_5Y','synthetic-local-key')",
                     (snapshot_id, TENANT, iid, source_id, "gs://synthetic-browser-no-cloud-claim/" + snapshot_id, sha256(b"{}").hexdigest(), captured, captured))
    with store.transaction():
        store.refresh(TENANT)
        intake = store.intakes[iid]
        intake.update({"source_id": source_id, "source_policy_version": 1, "source_snapshot_id": snapshot_id,
                       "source_snapshot_version": 1, "intake_method": "MANUAL", "parser_release_id": None, "parser_run_id": None})
        intake["version"] += 1
        store.flush()
    return {**case, "listing_id": listing_id}


class BrowserModelRuntime:
    """Explicit inference injection; never selected by the production factory."""

    def __init__(self, *, observe):
        self.observe = observe

    def infer(self, **kwargs):
        self.observe(kwargs)
        model = ModelVersion(model_name="sitescore", version="synthetic-browser-v1",
                             artifact_uri="gs://synthetic-browser-no-cloud-claim/model.zip",
                             dataset_snapshot_id="synthetic-browser-training", feature_schema_version=SITESCORE_FEATURE_VERSION,
                             label_version="synthetic-label", metrics={"mae": 8200.0}, stage=ModelStage.PRODUCTION,
                             aliases=frozenset({ModelAlias.PRODUCTION}), run_id="synthetic-browser-mlflow",
                             git_sha="synthetic", approved_by="synthetic-test-only", approved_at=datetime.now(UTC))
        binding = ModelBinding.from_model_version("sitescore", model, artifact_sha256="sha256:" + "a" * 64,
                                                 engine="lightgbm.LGBMRegressor", mlflow_run_id="synthetic-browser-mlflow")
        n = len(kwargs["rows"])
        return ModelInferenceResult(binding=binding, point=(315000.0,) * n, lower=(270000.0,) * n,
                                    upper=(360000.0,) * n, engine="lightgbm.LGBMRegressor",
                                    artifact_sha256="sha256:" + "a" * 64,
                                    model_metadata={"output_transform": dict(SITESCORE_OUTPUT_TRANSFORM)})
