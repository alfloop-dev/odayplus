#!/usr/bin/env python3
"""Tests for ephemeral staging IaC, lifecycle management, cleanup, and orphan scanning."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from product_ops.deployment.staging_lifecycle import _ROLLBACK_PROBE_TAG as ROLLBACK_PROBE_TAG
from product_ops.deployment.staging_lifecycle import (
    TENANT_ID_PATTERN,
    UNVERIFIABLE_STATE_PREFIX,
    ReleaseIdentityConflict,
    ReleaseStateUnverifiable,
    StagingConfig,
    cleanup_ephemeral_staging,
    compute_release_hash,
    create_ephemeral_staging,
    derive_release_tenant_id,
    extend_staging_ttl,
    generate_staging_labels,
    generate_tfvars,
    get_ephemeral_resource_names,
    is_staging_ephemeral_resource,
    main,
    make_terraform_creation_executor,
    make_terraform_deletion_executor,
    parse_module_variables,
    plan_staging_resources,
    release_label_value,
    resolve_tenant_id,
    scan_orphans,
    validate_immutable_release_identity,
    validate_module_contract,
    validate_staging_config,
    validate_tfvars_against_module,
)

MODULE_DIR = ROOT / "infra/terraform/modules/ephemeral_staging"

# RFC 4122 URL namespace and the release tenant name prefix, written out so the
# oracle below does not reuse the implementation's constants.
RFC4122_URL_NAMESPACE = "6ba7b811-9dad-11d1-80b4-00c04fd430c8"
RELEASE_TENANT_NAME_PREFIX = "oday-plus:ephemeral-staging:tenant:"
UUID_LOWER_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def expected_release_tenant(release_id: str) -> str:
    """RFC 4122 section 4.3 UUIDv5, computed by hand (SHA-1, version 5, variant 10)."""

    import hashlib

    digest = bytearray(
        hashlib.sha1(  # noqa: S324 - RFC 4122 name-based UUID, not a security hash
            bytes.fromhex(RFC4122_URL_NAMESPACE.replace("-", ""))
            + (RELEASE_TENANT_NAME_PREFIX + release_id).encode("utf-8")
        ).digest()[:16]
    )
    digest[6] = (digest[6] & 0x0F) | 0x50
    digest[8] = (digest[8] & 0x3F) | 0x80
    raw = digest.hex()
    return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"



class EphemeralStagingLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.valid_config = StagingConfig(
            release_id="odp-20260824-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            project_id="oday-staging-proj",
            region="asia-east1",
            cloud_sql_instance_name="oday-staging-pg",
            cloud_sql_connection_name="oday-staging-proj:asia-east1:oday-staging-pg",
            network_name="oday-staging-vpc",
            subnetwork_name="oday-staging-subnet",
            kms_key_id="projects/oday-staging-proj/locations/asia-east1/keyRings/staging/cryptoKeys/release",
            deployer_service_account_email="deployer@oday-staging-proj.iam.gserviceaccount.com",
            api_image="asia-east1-docker.pkg.dev/proj/repo/api@sha256:" + "c" * 64,
            web_image="asia-east1-docker.pkg.dev/proj/repo/web@sha256:" + "d" * 64,
            worker_image="asia-east1-docker.pkg.dev/proj/repo/worker@sha256:" + "e" * 64,
            scheduler_image="asia-east1-docker.pkg.dev/proj/repo/scheduler@sha256:" + "f" * 64,
            ttl_hours=24,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )

    def test_staging_config_validation_success(self) -> None:
        errors = validate_staging_config(self.valid_config)
        self.assertEqual(errors, [])

    def test_staging_config_validation_invalid_fields(self) -> None:
        # Invalid release_id
        bad_cfg = dataclasses_replace(self.valid_config, release_id="invalid id with spaces")
        self.assertTrue(any("release_id" in err for err in validate_staging_config(bad_cfg)))

        # Invalid owner_task_id
        bad_cfg = dataclasses_replace(self.valid_config, owner_task_id="")
        self.assertTrue(any("owner_task_id" in err for err in validate_staging_config(bad_cfg)))

        bad_cfg = dataclasses_replace(self.valid_config, owner_task_id="invalid task id with spaces")
        self.assertTrue(any("owner_task_id" in err for err in validate_staging_config(bad_cfg)))

        # Invalid candidate_sha
        bad_cfg = dataclasses_replace(self.valid_config, candidate_sha="not-a-40-char-sha")
        self.assertTrue(any("candidate_sha" in err for err in validate_staging_config(bad_cfg)))

        # Invalid manifest_digest
        bad_cfg = dataclasses_replace(self.valid_config, manifest_digest="bad-digest")
        self.assertTrue(any("manifest_digest" in err for err in validate_staging_config(bad_cfg)))

        # Invalid image (missing digest)
        bad_cfg = dataclasses_replace(self.valid_config, api_image="gcr.io/repo/api:latest")
        self.assertTrue(any("api_image" in err for err in validate_staging_config(bad_cfg)))

        bad_cfg = dataclasses_replace(self.valid_config, web_image="gcr.io/repo/web:latest")
        self.assertTrue(any("web_image" in err for err in validate_staging_config(bad_cfg)))

        bad_cfg = dataclasses_replace(self.valid_config, worker_image="gcr.io/repo/worker:latest")
        self.assertTrue(any("worker_image" in err for err in validate_staging_config(bad_cfg)))

        bad_cfg = dataclasses_replace(self.valid_config, scheduler_image="gcr.io/repo/scheduler:latest")
        self.assertTrue(any("scheduler_image" in err for err in validate_staging_config(bad_cfg)))

        # Invalid TTL
        bad_cfg = dataclasses_replace(self.valid_config, ttl_hours=0)
        self.assertTrue(any("ttl_hours" in err for err in validate_staging_config(bad_cfg)))

        bad_cfg = dataclasses_replace(self.valid_config, ttl_hours=200)
        self.assertTrue(any("ttl_hours" in err for err in validate_staging_config(bad_cfg)))

    def test_naming_collision_avoidance_and_length_limits(self) -> None:
        # Two very long release IDs differing only in the last character
        rel1 = "odp-20260824-feature-very-long-branch-name-segment-001"
        rel2 = "odp-20260824-feature-very-long-branch-name-segment-002"

        names1 = get_ephemeral_resource_names(rel1, "oday-staging-proj-very-long-30")
        names2 = get_ephemeral_resource_names(rel2, "oday-staging-proj-very-long-30")

        # Names must be strictly different (no collision)
        self.assertNotEqual(names1["sa_runtime"], names2["sa_runtime"])
        self.assertNotEqual(names1["database_name"], names2["database_name"])
        self.assertNotEqual(names1["bucket_name"], names2["bucket_name"])
        self.assertNotEqual(names1["cloud_run_api"], names2["cloud_run_api"])

        # GCP Limits verification
        # Service account account_id: max 30 chars
        self.assertLessEqual(len(names1["sa_runtime"]), 30)
        self.assertLessEqual(len(names1["sa_web"]), 30)
        self.assertLessEqual(len(names1["sa_worker"]), 30)

        # Cloud SQL DB & User: max 63 chars
        self.assertLessEqual(len(names1["database_name"]), 63)
        self.assertLessEqual(len(names1["database_user"]), 63)

        # GCS Bucket: max 63 chars
        self.assertLessEqual(len(names1["bucket_name"]), 63)

        # Cloud Run Service: max 63 chars
        self.assertLessEqual(len(names1["cloud_run_api"]), 63)
        self.assertLessEqual(len(names1["cloud_run_web"]), 63)

    def test_generate_staging_labels(self) -> None:
        now = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)
        rel_hash = compute_release_hash("odp-20260824-001")
        labels = generate_staging_labels(
            release_id="odp-20260824-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            ttl_hours=24,
            created_at=now,
        )

        self.assertEqual(labels["app"], "oday-plus")
        self.assertEqual(labels["environment"], "staging")
        self.assertEqual(labels["managed_by"], "terraform")
        self.assertEqual(labels["ephemeral"], "true")
        self.assertEqual(labels["release_id"], f"odp-20260824-001-{rel_hash}")
        self.assertEqual(labels["tenant"], "cba32f7e-2135-5b95-83b7-7daec13fc2b8")
        self.assertEqual(labels["candidate_sha"], "a" * 40)
        self.assertEqual(labels["manifest_digest_prefix"], "b" * 16)
        self.assertEqual(labels["owner_task"], "odp-ephemeral-staging-iac-001")
        self.assertEqual(labels["created_at"], "2026-08-24-12-00-00")
        self.assertEqual(labels["expires_at"], "2026-08-25-12-00-00")

    def test_tenant_isolation_explicit_and_default(self) -> None:
        # Default tenant derived from release_id
        labels_default = generate_staging_labels(
            release_id="odp-20260824-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )
        self.assertEqual(labels_default["tenant"], "cba32f7e-2135-5b95-83b7-7daec13fc2b8")

        # Explicit tenant passed
        labels_explicit = generate_staging_labels(
            release_id="odp-20260824-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            tenant_id="custom-tenant-42",
        )
        self.assertEqual(labels_explicit["tenant"], "custom-tenant-42")

        cfg_tenant = dataclasses_replace(self.valid_config, tenant_id="custom-tenant-42")
        tfvars = generate_tfvars(cfg_tenant)
        self.assertEqual(tfvars["tenant_id"], "custom-tenant-42")

        names = get_ephemeral_resource_names("odp-20260824-001", "oday-staging-proj", tenant_id="custom-tenant-42")
        self.assertEqual(names["tenant_id"], "custom-tenant-42")

    def test_mandatory_labels_cannot_be_overridden(self) -> None:
        rel_hash = compute_release_hash("odp-20260824-001")
        labels = generate_staging_labels(
            release_id="odp-20260824-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            additional_labels={
                "managed_by": "unsafe-script",
                "environment": "prod",
                "ephemeral": "false",
                "release_id": "other-release",
                "custom_label": "retained",
            },
        )

        self.assertEqual(labels["managed_by"], "terraform")
        self.assertEqual(labels["environment"], "staging")
        self.assertEqual(labels["ephemeral"], "true")
        self.assertEqual(labels["release_id"], f"odp-20260824-001-{rel_hash}")
        self.assertEqual(labels["custom_label"], "retained")

    def test_generate_tfvars(self) -> None:
        now = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)
        tfvars = generate_tfvars(self.valid_config, created_at=now)
        self.assertEqual(tfvars["project_id"], "oday-staging-proj")
        self.assertEqual(tfvars["release_id"], "odp-20260824-001")
        # An omitted tenant resolves to the deterministic release-derived tenant.
        # Emitting "" here would be rejected by the module's tenant_id validation.
        self.assertEqual(tfvars["tenant_id"], derive_release_tenant_id("odp-20260824-001"))
        self.assertEqual(tfvars["candidate_sha"], "a" * 40)
        self.assertEqual(tfvars["ttl_hours"], 24)
        self.assertEqual(tfvars["created_at"], "2026-08-24T12:00:00Z")

    def test_plan_staging_resources(self) -> None:
        resources = plan_staging_resources(self.valid_config)
        types = [r.resource_type for r in resources]
        names = [r.resource_name for r in resources]

        self.assertIn("google_sql_database", types)
        self.assertIn("google_sql_user", types)
        self.assertIn("google_secret_manager_secret", types)
        self.assertIn("google_storage_bucket", types)
        self.assertIn("google_service_account", types)
        self.assertIn("google_pubsub_topic", types)
        self.assertIn("google_pubsub_subscription", types)
        self.assertIn("google_cloud_run_v2_service", types)
        self.assertEqual(types.count("google_cloud_run_v2_job"), 4)
        self.assertTrue(any("migration" in n for n in names))
        self.assertTrue(any("worker" in n for n in names))
        self.assertTrue(any("scheduler" in n for n in names))
        self.assertIn("google_cloud_scheduler_job", types)

        rel_hash = compute_release_hash("odp-20260824-001")
        self.assertIn(f"stg_odp_20260824_001_{rel_hash}", names)
        self.assertIn(f"stg_odp_20260824_001_{rel_hash}_app", names)
        self.assertTrue(any("worker-trigger" in n for n in names))

        for r in resources:
            self.assertEqual(r.labels["managed_by"], "terraform")
            self.assertEqual(r.labels["ephemeral"], "true")
            self.assertEqual(r.labels["app"], "oday-plus")

    def test_create_ephemeral_staging_receipt_dry_run(self) -> None:
        now = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)
        receipt = create_ephemeral_staging(self.valid_config, dry_run=True, now=now)

        self.assertTrue(receipt.success)
        self.assertEqual(receipt.action, "create")
        self.assertEqual(receipt.release_id, "odp-20260824-001")
        self.assertEqual(receipt.candidate_sha, "a" * 40)
        self.assertEqual(receipt.metadata["scheduler_paused"], True)
        self.assertTrue(len(receipt.resources) > 0)
        for r in receipt.resources:
            self.assertEqual(r["status"], "planned")
            self.assertIn("labels", r)
            self.assertEqual(r["labels"]["managed_by"], "terraform")

    def test_create_ephemeral_staging_non_dry_run_requires_executor(self) -> None:
        # Non dry run without executor fails closed
        receipt = create_ephemeral_staging(self.valid_config, dry_run=False)
        self.assertFalse(receipt.success)
        self.assertTrue(receipt.remediation_required)
        self.assertTrue(any("creation_executor" in err for err in receipt.errors))

        # With executor succeeds
        def mock_executor(cfg: StagingConfig, res: list) -> bool:
            return True

        receipt_exec = create_ephemeral_staging(self.valid_config, dry_run=False, creation_executor=mock_executor)
        self.assertTrue(receipt_exec.success)
        self.assertFalse(receipt_exec.remediation_required)
        for r in receipt_exec.resources:
            self.assertEqual(r["status"], "provisioned")

        empty_receipt = create_ephemeral_staging(
            self.valid_config,
            dry_run=False,
            creation_executor=lambda _cfg, _resources: [],
        )
        self.assertFalse(empty_receipt.success)
        self.assertTrue(empty_receipt.remediation_required)

    def test_cleanup_exact_label_matching_and_safety(self) -> None:
        target_release = "odp-20260824-001"
        other_release = "odp-20260823-999"

        target_labels = generate_staging_labels(
            release_id=target_release,
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )
        other_labels = generate_staging_labels(
            release_id=other_release,
            candidate_sha="1" * 40,
            manifest_digest="sha256:" + "2" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )

        inventory = [
            # Target staging resources (should be deleted)
            {"id": "db-1", "type": "google_sql_database", "labels": target_labels},
            {"id": "bucket-1", "type": "google_storage_bucket", "labels": target_labels},
            {"id": "svc-1", "type": "google_cloud_run_v2_service", "labels": target_labels},
            # Different staging release (must NOT be deleted)
            {"id": "db-2", "type": "google_sql_database", "labels": other_labels},
            # Missing managed_by=terraform (must NOT be deleted by standard cleanup)
            {
                "id": "unmanaged-db",
                "type": "google_sql_database",
                "labels": {"app": "oday-plus", "environment": "staging", "ephemeral": "true", "release_id": target_release},
            },
            # Production resource (must NEVER be deleted)
            {
                "id": "prod-db",
                "type": "google_sql_database",
                "labels": {"app": "oday-plus", "environment": "prod", "managed_by": "terraform"},
            },
            # Long-lived shared infrastructure (must NEVER be deleted)
            {
                "id": "shared-vpc",
                "type": "google_compute_network",
                "labels": {"app": "oday-plus", "environment": "staging", "ephemeral": "false"},
            },
        ]

        def mock_deleter(res: dict) -> bool:
            return True

        receipt = cleanup_ephemeral_staging(
            release_id=target_release,
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            dry_run=False,
            deletion_executor=mock_deleter,
        )

        self.assertTrue(receipt.success)
        deleted_ids = [r["id"] for r in receipt.resources]
        self.assertEqual(sorted(deleted_ids), ["bucket-1", "db-1", "svc-1"])
        self.assertNotIn("db-2", deleted_ids)
        self.assertNotIn("unmanaged-db", deleted_ids)
        self.assertNotIn("prod-db", deleted_ids)
        self.assertNotIn("shared-vpc", deleted_ids)

    def test_cleanup_empty_inventory_fails_without_allow_empty(self) -> None:
        receipt = cleanup_ephemeral_staging(
            release_id="odp-20260824-001",
            project_id="oday-staging-proj",
            resource_inventory=[],
            dry_run=True,
            allow_empty=False,
        )
        self.assertFalse(receipt.success)
        self.assertTrue(any("No matching ephemeral staging resources found" in err for err in receipt.errors))

        receipt_allowed = cleanup_ephemeral_staging(
            release_id="odp-20260824-001",
            project_id="oday-staging-proj",
            resource_inventory=[],
            dry_run=True,
            allow_empty=True,
        )
        self.assertFalse(receipt_allowed.success)
        self.assertIn("allow_empty option cannot authorize", receipt_allowed.errors[0])

    def test_cleanup_rejects_broad_wildcard_targets(self) -> None:
        for bad_target in ("*", "all", "prod", "production", "dev", ""):
            receipt = cleanup_ephemeral_staging(
                release_id=bad_target,
                project_id="oday-staging-proj",
                resource_inventory=[],
                dry_run=False,
            )
            self.assertFalse(receipt.success)
            self.assertTrue(receipt.remediation_required)
            self.assertTrue(len(receipt.errors) > 0)

    def test_cleanup_failure_flags_remediation(self) -> None:
        target_labels = generate_staging_labels(
            release_id="odp-20260824-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )
        inventory = [
            {"id": "db-fail", "type": "google_sql_database", "labels": target_labels},
        ]

        def failing_executor(res: dict) -> bool:
            raise RuntimeError("Cloud SQL API error: database locked")

        receipt = cleanup_ephemeral_staging(
            release_id="odp-20260824-001",
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            dry_run=False,
            deletion_executor=failing_executor,
        )

        self.assertFalse(receipt.success)
        self.assertTrue(receipt.remediation_required)
        self.assertTrue(any("database locked" in err for err in receipt.errors))

    def test_cleanup_rejects_missing_ttl_labels(self) -> None:
        labels = generate_staging_labels(
            release_id="odp-20260824-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )
        labels.pop("expires_at")
        receipt = cleanup_ephemeral_staging(
            release_id="odp-20260824-001",
            project_id="oday-staging-proj",
            resource_inventory=[{"id": "unsafe", "type": "bucket", "labels": labels}],
            dry_run=False,
            allow_empty=False,
        )
        self.assertFalse(receipt.success)
        # The resource shares the release label but fails full ownership
        # validation (missing expires_at), so the new sibling-verification
        # gate refuses the entire release-scoped cleanup.
        self.assertTrue(
            any("incomplete or invalid ownership labels" in e for e in receipt.errors)
            or any("No matching ephemeral staging resources" in e for e in receipt.errors),
            f"Expected sibling-verification or no-match error, got: {receipt.errors}",
        )
        self.assertTrue(receipt.remediation_required)

    def test_scan_orphans_detects_expired_and_unmanaged(self) -> None:
        now = datetime(2026, 8, 25, 14, 0, 0, tzinfo=UTC)
        fresh_time = now - timedelta(hours=2)
        expired_time = now - timedelta(hours=26)

        fresh_labels = generate_staging_labels(
            release_id="odp-fresh-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            created_at=fresh_time,
            ttl_hours=24,
        )
        expired_labels = generate_staging_labels(
            release_id="odp-expired-001",
            candidate_sha="c" * 40,
            manifest_digest="sha256:" + "d" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            created_at=expired_time,
            ttl_hours=24,
        )
        unmanaged_labels = {
            "app": "oday-plus",
            "environment": "staging",
            "ephemeral": "true",
            "managed_by": "custom_script",
            "release_id": "odp-orphan-001",
        }

        inventory = [
            {
                "id": "fresh-res",
                "type": "google_sql_database",
                "raw_release_id": "odp-fresh-001",
                "labels": fresh_labels,
            },
            {
                "id": "expired-res",
                "type": "google_sql_database",
                "raw_release_id": "odp-expired-001",
                "labels": expired_labels,
            },
            {"id": "unmanaged-res", "type": "google_storage_bucket", "labels": unmanaged_labels},
            {"id": "prod-res", "type": "google_sql_database", "labels": {"environment": "prod"}},
        ]

        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            now=now,
            auto_cleanup=False,
        )

        self.assertEqual(result.total_scanned, 4)
        self.assertEqual(result.active_count, 1)
        self.assertEqual(result.expired_count, 1)
        self.assertEqual(result.orphan_count, 2)  # expired-res and unmanaged-res
        self.assertIn(release_label_value("odp-expired-001"), result.expired_releases)
        self.assertTrue(len(result.alerts) >= 2)

    def test_scan_orphans_reports_staging_candidate_missing_app_label(self) -> None:
        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=[
                {
                    "id": "missing-app",
                    "type": "google_sql_database",
                    "labels": {
                        "environment": "staging",
                        "ephemeral": "true",
                        "release_id": "odp-orphan-001",
                    },
                }
            ],
            now=datetime(2026, 8, 25, 14, 0, 0, tzinfo=UTC),
            auto_cleanup=True,
        )
        self.assertEqual(result.orphan_count, 1)
        self.assertEqual(result.failed_cleanups, 1)
        self.assertEqual(len(result.remediation_tasks), 1)
        self.assertIn("incomplete staging identity", result.orphan_resources[0]["reason"])

    def test_extend_staging_ttl_enforces_limits_owner_and_reason(self) -> None:
        curr_expires = datetime(2026, 8, 24, 18, 0, 0, tzinfo=UTC)
        created_at = datetime(2026, 8, 23, 18, 0, 0, tzinfo=UTC)

        # Successful extension (12h)
        ext = extend_staging_ttl(
            release_id="odp-20260824-001",
            extend_hours=12,
            reason="Investigating intermittent E2E timeout in worker drill",
            owner="Antigravity3",
            current_expires_at=curr_expires,
            created_at=created_at,
        )
        self.assertEqual(ext["release_id"], "odp-20260824-001")
        self.assertEqual(ext["extended_by_hours"], 12)
        self.assertEqual(ext["owner"], "Antigravity3")
        self.assertEqual(ext["new_expires_at"], "2026-08-25T06:00:00Z")

        # Missing created_at must be rejected (cannot omit or infer)
        with self.assertRaises(ValueError):
            extend_staging_ttl(
                release_id="odp-20260824-001",
                extend_hours=12,
                reason="debugging",
                owner="Antigravity3",
                current_expires_at=curr_expires,
                created_at=None,
            )

        # Inverted created_at > current_expires_at must be rejected
        with self.assertRaises(ValueError):
            extend_staging_ttl(
                release_id="odp-20260824-001",
                extend_hours=12,
                reason="debugging",
                owner="Antigravity3",
                current_expires_at=curr_expires,
                created_at=curr_expires + timedelta(hours=1),
            )

        # An actually 168h-old release cannot be extended by even 1h (exceeds max 168h TTL)
        old_created = datetime(2026, 8, 24, 0, 0, 0, tzinfo=UTC)
        old_expires = datetime(2026, 8, 31, 0, 0, 0, tzinfo=UTC)  # 168h from old_created
        with self.assertRaises(ValueError):
            extend_staging_ttl(
                release_id="odp-20260824-001",
                extend_hours=1,
                reason="debugging",
                owner="Antigravity3",
                current_expires_at=old_expires,
                created_at=old_created,
            )

        # 999h extension must be rejected
        with self.assertRaises(ValueError):
            extend_staging_ttl(
                release_id="odp-20260824-001",
                extend_hours=999,
                reason="debugging",
                owner="Antigravity3",
                current_expires_at=curr_expires,
                created_at=created_at,
            )

        # A caller cannot weaken the hard product cap by passing a larger
        # max_total_ttl_hours policy.
        with self.assertRaises(ValueError):
            extend_staging_ttl(
                release_id="odp-20260824-001",
                extend_hours=1,
                reason="debugging",
                owner="Antigravity3",
                current_expires_at=curr_expires,
                created_at=created_at,
                max_total_ttl_hours=999,
            )

        # Total TTL > 168h must be rejected
        with self.assertRaises(ValueError):
            extend_staging_ttl(
                release_id="odp-20260824-001",
                extend_hours=150,
                reason="debugging",
                owner="Antigravity3",
                current_expires_at=curr_expires,
                created_at=created_at,
            )

        # Missing reason raises ValueError
        with self.assertRaises(ValueError):
            extend_staging_ttl(
                release_id="odp-20260824-001",
                extend_hours=12,
                reason="",
                owner="Antigravity3",
                current_expires_at=curr_expires,
                created_at=created_at,
            )

        # Missing owner raises ValueError
        with self.assertRaises(ValueError):
            extend_staging_ttl(
                release_id="odp-20260824-001",
                extend_hours=12,
                reason="debugging",
                owner="",
                current_expires_at=curr_expires,
                created_at=created_at,
            )

    def test_release_label_collision_avoidance_for_ambiguous_ids(self) -> None:
        """Verify release IDs differing only by punctuation or case never collide in label or cleanup."""
        ambiguous_ids = ["rel_1.0", "rel.1.0", "rel-1-0", "REL_1.0", "rel_1_0"]
        labels_by_id = {}
        for rid in ambiguous_ids:
            lbl = release_label_value(rid)
            self.assertLessEqual(len(lbl), 63)
            self.assertNotIn(lbl, labels_by_id.values(), f"Collision detected for release_id {rid}")
            labels_by_id[rid] = lbl

        # Verify that generate_staging_labels and is_staging_ephemeral_resource enforce exact release isolation
        staging_labels_by_id = {
            rid: generate_staging_labels(
                release_id=rid,
                candidate_sha="a" * 40,
                manifest_digest="sha256:" + "b" * 64,
                owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            )
            for rid in ambiguous_ids
        }

        # Each release must match ONLY its own target_release_id and reject all other ambiguous variants
        for target_rid in ambiguous_ids:
            for candidate_rid, candidate_lbl in staging_labels_by_id.items():
                is_match = is_staging_ephemeral_resource(candidate_lbl, target_rid)
                if candidate_rid == target_rid:
                    self.assertTrue(is_match, f"Expected exact match for {target_rid}")
                else:
                    self.assertFalse(is_match, f"Expected non-match between {target_rid} and {candidate_rid}")

        # Inventory cleanup test: cleanup for rel-1-0 cleans ONLY rel-1-0 and leaves others untouched
        inventory = [
            {"id": f"res-{rid}", "type": "google_sql_database", "labels": staging_labels_by_id[rid]}
            for rid in ambiguous_ids
        ]
        deleted_ids: list[str] = []

        def track_deletion(r: Any) -> bool:
            deleted_ids.append(r["id"])
            return True

        receipt = cleanup_ephemeral_staging(
            release_id="rel-1-0",
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            dry_run=False,
            deletion_executor=track_deletion,
        )
        self.assertTrue(receipt.success)
        self.assertEqual(deleted_ids, ["res-rel-1-0"])
        self.assertEqual(len(receipt.resources), 1)

    def test_auto_cleanup_and_state_mapping_for_expired_labeled_resources(self) -> None:
        """Verify scan_orphans auto-cleanup matches labeled resources and correctly resolves state paths."""
        now = datetime(2026, 8, 25, 14, 0, 0, tzinfo=UTC)
        expired_time = now - timedelta(hours=26)
        raw_release_id = "odp-20260824-001"
        rel_label = release_label_value(raw_release_id)

        expired_labels = generate_staging_labels(
            release_id=raw_release_id,
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            created_at=expired_time,
            ttl_hours=24,
        )
        self.assertEqual(expired_labels["release_id"], rel_label)

        # Inventory item carrying only the GCP label value for release_id
        inventory = [
            {
                "id": "projects/p/instances/i/databases/stg_db",
                "type": "google_sql_database",
                "raw_release_id": raw_release_id,
                "labels": dict(expired_labels),
            }
        ]

        deleted_items: list[str] = []

        def mock_cleaner(res: Mapping[str, Any]) -> bool:
            deleted_items.append(str(res.get("id")))
            return True

        # Scan with auto_cleanup=True must successfully delete the expired resource
        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            now=now,
            auto_cleanup=True,
            deletion_executor=mock_cleaner,
        )

        self.assertEqual(result.expired_count, 1)
        self.assertEqual(result.orphan_count, 1)
        self.assertEqual(result.cleaned_count, 1)
        self.assertEqual(result.failed_cleanups, 0)
        self.assertEqual(deleted_items, ["projects/p/instances/i/databases/stg_db"])

        # Test state path resolution for both raw ID and label value
        import tempfile
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            from product_ops.deployment.staging_lifecycle import _terraform_state_paths
            # First write a tfvars using raw release ID
            state_p, vars_p, inv_p = _terraform_state_paths(raw_release_id, tmp_path)
            vars_p.write_text(json.dumps({"release_id": raw_release_id}), encoding="utf-8")
            state_p.touch()

            # Looking up by label value must resolve to the EXACT SAME state and vars file
            lookup_state_p, lookup_vars_p, lookup_inv_p = _terraform_state_paths(rel_label, tmp_path)
            self.assertEqual(state_p.resolve(), lookup_state_p.resolve())
            self.assertEqual(vars_p.resolve(), lookup_vars_p.resolve())

    def test_label_only_inventory_is_reported_but_never_auto_deleted(self) -> None:
        """A hashed release label is not reversible and cannot authorize deletion."""
        now = datetime(2026, 8, 25, 14, 0, 0, tzinfo=UTC)
        raw_release_id = "odp-label-only-001"
        labels = generate_staging_labels(
            release_id=raw_release_id,
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            created_at=now - timedelta(hours=26),
            ttl_hours=24,
        )
        deleted: list[str] = []

        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=[
                {"id": "label-only", "type": "google_sql_database", "labels": labels}
            ],
            now=now,
            auto_cleanup=True,
            deletion_executor=lambda resource: deleted.append(str(resource["id"])) or True,
        )

        self.assertEqual(result.expired_count, 1)
        self.assertEqual(result.cleaned_count, 0)
        self.assertEqual(result.failed_cleanups, 1)
        self.assertEqual(deleted, [])
        self.assertIn("authoritative raw_release_id", result.orphan_resources[0]["reason"])

    def test_rerun_create_preserves_authoritative_created_at(self) -> None:
        """Verify that rerunning create for the same release preserves existing created_at and does not refresh TTL."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            first_time = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)
            second_time = datetime(2026, 8, 24, 14, 0, 0, tzinfo=UTC)  # 2 hours later

            cfg = dataclasses_replace(self.valid_config, created_at="", release_id="odp-rerun-test-001")
            planned_first = plan_staging_resources(cfg, created_at=first_time)

            from product_ops.deployment.staging_lifecycle import (
                _terraform_state_paths,
                make_terraform_creation_executor,
            )
            state_p, vars_p, inv_p = _terraform_state_paths(cfg.release_id, tmp_path)

            # Mock executor to simulate Terraform apply by writing files
            executor = make_terraform_creation_executor(
                module_dir=MODULE_DIR,
                state_dir=tmp_path,
                initialize=False,
            )
            # Patch _run_terraform inside executor
            import unittest.mock as mock
            with mock.patch("product_ops.deployment.staging_lifecycle._run_terraform"), mock.patch("product_ops.deployment.staging_lifecycle._live_gcloud"):
                # First run at 12:00:00Z
                executor(cfg, planned_first)
                self.assertTrue(vars_p.is_file())
                first_vars = json.loads(vars_p.read_text(encoding="utf-8"))
                self.assertEqual(first_vars["created_at"], "2026-08-24T12:00:00Z")

                # Second run at 14:00:00Z without created_at (simulate CLI rerun)
                planned_second = plan_staging_resources(cfg, created_at=second_time)
                executor(cfg, planned_second)
                second_vars = json.loads(vars_p.read_text(encoding="utf-8"))

                # Authoritative timestamp MUST NOT have changed to 14:00:00Z
                self.assertEqual(second_vars["created_at"], "2026-08-24T12:00:00Z")
                inv_data = json.loads(inv_p.read_text(encoding="utf-8"))
                self.assertEqual(inv_data[0]["created_at"], "2026-08-24T12:00:00Z")
                self.assertEqual(inv_data[0]["expires_at"], "2026-08-25T12:00:00Z")

    def test_create_failure_triggers_exact_cleanup(self) -> None:
        """Verify that create failure automatically executes failure-path cleanup to delete partial resources."""
        cleaned_resources: list[str] = []

        def failing_creator(cfg: StagingConfig, res: Any) -> bool:
            raise RuntimeError("Cloud Run API quota exceeded during service deployment")

        def mock_cleaner(res: Mapping[str, Any]) -> bool:
            cleaned_resources.append(str(res.get("type")))
            return True

        receipt = create_ephemeral_staging(
            self.valid_config,
            dry_run=False,
            creation_executor=failing_creator,
            cleanup_executor=mock_cleaner,
        )

        self.assertFalse(receipt.success)
        self.assertTrue(receipt.remediation_required)
        self.assertTrue(any("quota exceeded" in err for err in receipt.errors))
        # Failure cleanup must have been called for planned resources
        self.assertTrue(len(cleaned_resources) > 0)
        self.assertIn("failure_cleanup_receipt", receipt.metadata)
        self.assertTrue(receipt.metadata["failure_cleanup_receipt"]["success"])
        self.assertIn("failure-path cleanup succeeded", receipt.remediation_notes)

    def test_future_creation_timestamp_is_rejected(self) -> None:
        """Verify that created_at in the future is rejected to prevent bypassing TTL policy."""
        now = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)

        # Future timestamp in 2099
        future_cfg = dataclasses_replace(self.valid_config, created_at="2099-01-01T00:00:00Z")
        errors = validate_staging_config(future_cfg, now=now)
        self.assertTrue(any("cannot be in the future" in err for err in errors))

        # Future timestamp +1 hour
        near_future_cfg = dataclasses_replace(self.valid_config, created_at="2026-08-24T13:00:00Z")
        errors = validate_staging_config(near_future_cfg, now=now)
        self.assertTrue(any("cannot be in the future" in err for err in errors))

        # Timestamp within 5-min clock skew is allowed
        skew_cfg = dataclasses_replace(self.valid_config, created_at="2026-08-24T12:03:00Z")
        self.assertEqual(validate_staging_config(skew_cfg, now=now), [])

        # create_ephemeral_staging with future timestamp fails
        receipt = create_ephemeral_staging(future_cfg, dry_run=True, now=now)
        self.assertFalse(receipt.success)
        self.assertTrue(any("cannot be in the future" in err for err in receipt.errors))

        # extend_staging_ttl with future created_at raises ValueError
        with self.assertRaises(ValueError):
            extend_staging_ttl(
                release_id="odp-20260824-001",
                extend_hours=12,
                reason="debugging",
                owner="Antigravity",
                current_expires_at=datetime(2099, 1, 2, 0, 0, 0, tzinfo=UTC),
                created_at=datetime(2099, 1, 1, 0, 0, 0, tzinfo=UTC),
                now=now,
            )

    def test_validate_module_contract(self) -> None:
        errors = validate_module_contract(MODULE_DIR)
        self.assertEqual(errors, [])

    def test_workflow_entrypoints_are_unmodified(self) -> None:
        # Check that runtime workflow files are preserved and no secondary workflow created
        workflows_dir = ROOT / ".github/workflows"
        if workflows_dir.is_dir():
            files = [f.name for f in workflows_dir.iterdir() if f.is_file()]
            # Ensure deploy-dev.yml is present and untouched
            self.assertIn("deploy-dev.yml", files)

    def test_scan_orphans_active_over_policy_resource_is_remediation_only_and_not_auto_deleted(self) -> None:
        """Verify that an active resource whose TTL exceeds scanner max_ttl_hours is remediation-only and never auto-deleted."""
        now = datetime(2026, 8, 25, 14, 0, 0, tzinfo=UTC)
        created_time = datetime(2026, 8, 25, 14, 0, 0, tzinfo=UTC)

        labels = generate_staging_labels(
            release_id="odp-legal-168h-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            created_at=created_time,
            ttl_hours=168,
        )

        inventory = [
            {
                "id": "active-168h-res",
                "type": "google_sql_database",
                "raw_release_id": "odp-legal-168h-001",
                "labels": labels,
            },
        ]

        deleted_items: list[str] = []

        def mock_cleaner(res: Mapping[str, Any]) -> bool:
            deleted_items.append(str(res.get("id")))
            return True

        # Under default 24h scanner with auto_cleanup=True:
        # Must be active=1, expired=0, orphan=1, cleaned=0 (auto-deletion refused, remediation task generated)
        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            max_ttl_hours=24,
            now=now,
            auto_cleanup=True,
            deletion_executor=mock_cleaner,
        )

        self.assertEqual(result.active_count, 1)
        self.assertEqual(result.expired_count, 0)
        self.assertEqual(result.orphan_count, 1)
        self.assertEqual(result.cleaned_count, 0)
        self.assertEqual(deleted_items, [])
        self.assertEqual(result.failed_cleanups, 1)
        self.assertEqual(len(result.remediation_tasks), 1)
        self.assertEqual(result.remediation_tasks[0]["task_type"], "ephemeral_staging_orphan_remediation")
        self.assertTrue(any("active" in err.lower() and "automatic deletion refused" in err.lower() for err in result.remediation_tasks[0]["errors"]))
        self.assertTrue(any("exceeds maximum TTL" in alert for alert in result.alerts))

        # Under 168h scanner:
        # Resource is within policy and active -> orphan_count=0, remediation_tasks=0
        result_168 = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            max_ttl_hours=168,
            now=now,
            auto_cleanup=True,
            deletion_executor=mock_cleaner,
        )
        self.assertEqual(result_168.active_count, 1)
        self.assertEqual(result_168.expired_count, 0)
        self.assertEqual(result_168.orphan_count, 0)
        self.assertEqual(result_168.cleaned_count, 0)
        self.assertEqual(result_168.failed_cleanups, 0)
        self.assertEqual(len(result_168.remediation_tasks), 0)

    def test_scan_orphans_expired_over_policy_resource_is_auto_deleted_when_expired(self) -> None:
        """Verify that an over-policy resource is safely auto-deleted once it actually expires."""
        created_time = datetime(2026, 8, 25, 14, 0, 0, tzinfo=UTC)
        now_after_expiry = datetime(2026, 9, 2, 14, 0, 0, tzinfo=UTC)  # Past expiry

        labels = generate_staging_labels(
            release_id="odp-expired-168h-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            created_at=created_time,
            ttl_hours=168,
        )

        inventory = [
            {
                "id": "expired-168h-res",
                "type": "google_sql_database",
                "raw_release_id": "odp-expired-168h-001",
                "labels": labels,
            },
        ]

        deleted_items: list[str] = []

        def mock_cleaner(res: Mapping[str, Any]) -> bool:
            deleted_items.append(str(res.get("id")))
            return True

        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            max_ttl_hours=24,
            now=now_after_expiry,
            auto_cleanup=True,
            deletion_executor=mock_cleaner,
        )

        self.assertEqual(result.active_count, 0)
        self.assertEqual(result.expired_count, 1)
        self.assertEqual(result.orphan_count, 1)
        self.assertEqual(result.cleaned_count, 1)
        self.assertEqual(result.failed_cleanups, 0)
        self.assertEqual(deleted_items, ["expired-168h-res"])
        self.assertEqual(len(result.remediation_tasks), 0)

    def test_scan_orphans_validates_max_ttl_hours_bounds(self) -> None:
        """Verify that scan_orphans rejects max_ttl_hours outside 1..168."""
        inventory: list[dict[str, Any]] = []

        for bad_ttl in (0, -1, -24, 169, 500):
            with self.assertRaises(ValueError):
                scan_orphans(
                    project_id="oday-staging-proj",
                    resource_inventory=inventory,
                    max_ttl_hours=bad_ttl,
                )

        # Valid bounds work without error
        res_min = scan_orphans(project_id="oday-staging-proj", resource_inventory=inventory, max_ttl_hours=1)
        self.assertEqual(res_min.total_scanned, 0)
        res_max = scan_orphans(project_id="oday-staging-proj", resource_inventory=inventory, max_ttl_hours=168)
        self.assertEqual(res_max.total_scanned, 0)

    def test_cli_scan_orphans_validates_max_ttl_hours(self) -> None:
        """Verify that scan-orphans CLI command rejects invalid max_ttl_hours bounds."""
        import tempfile

        from product_ops.deployment.staging_lifecycle import main

        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tf:
            tf.write("[]")
            tf_path = tf.name

        try:
            # 0 must exit 1
            code_0 = main(["scan-orphans", "--project-id", "oday-staging-proj", "--inventory-file", tf_path, "--max-ttl-hours", "0"])
            self.assertEqual(code_0, 1)

            # 200 must exit 1
            code_200 = main(["scan-orphans", "--project-id", "oday-staging-proj", "--inventory-file", tf_path, "--max-ttl-hours", "200"])
            self.assertEqual(code_200, 1)

            # 24 must exit 0
            code_24 = main(["scan-orphans", "--project-id", "oday-staging-proj", "--inventory-file", tf_path, "--max-ttl-hours", "24"])
            self.assertEqual(code_24, 0)
        finally:
            Path(tf_path).unlink(missing_ok=True)

    def test_rerun_create_rejects_mismatched_candidate_sha_and_preserves_existing_state(self) -> None:
        """Regression test for Rollout Plan §5.2:

        Rerunning create for an existing release with a different candidate_sha must be
        rejected without modifying existing tfvars, inventory, or live state.
        """
        import tempfile
        import unittest.mock as mock

        from product_ops.deployment.staging_lifecycle import (
            _terraform_state_paths,
            make_terraform_creation_executor,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            first_time = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)

            # First run: candidate 'a'*40, manifest 'b'*64
            cfg1 = dataclasses_replace(
                self.valid_config,
                release_id="odp-immutable-test-001",
                candidate_sha="a" * 40,
                manifest_digest="sha256:" + "b" * 64,
                created_at="2026-08-24T12:00:00Z",
            )
            planned_first = plan_staging_resources(cfg1, created_at=first_time)
            _, vars_p, inv_p = _terraform_state_paths(cfg1.release_id, tmp_path)

            executor = make_terraform_creation_executor(
                module_dir=MODULE_DIR,
                state_dir=tmp_path,
                initialize=False,
            )

            with mock.patch("product_ops.deployment.staging_lifecycle._run_terraform"), mock.patch("product_ops.deployment.staging_lifecycle._live_gcloud"):
                # First run succeeds and writes initial tfvars/inventory
                executor(cfg1, planned_first)
                self.assertTrue(vars_p.is_file())
                first_vars = json.loads(vars_p.read_text(encoding="utf-8"))
                self.assertEqual(first_vars["candidate_sha"], "a" * 40)
                self.assertEqual(first_vars["manifest_digest"], "sha256:" + "b" * 64)

                # Second run: same release, but candidate_sha changed to 'e'*40
                cfg2 = dataclasses_replace(
                    cfg1,
                    candidate_sha="e" * 40,
                    manifest_digest="sha256:" + "f" * 64,
                )
                planned_second = plan_staging_resources(cfg2, created_at=first_time)

                with self.assertRaises(RuntimeError) as ctx:
                    executor(cfg2, planned_second)

                self.assertIn("immutable candidate_sha", str(ctx.exception).lower())
                self.assertIn("5.2", str(ctx.exception))

                # Verify persisted tfvars was NOT modified and still has original 'a'*40 and 'b'*64
                persisted_vars = json.loads(vars_p.read_text(encoding="utf-8"))
                self.assertEqual(persisted_vars["candidate_sha"], "a" * 40)
                self.assertEqual(persisted_vars["manifest_digest"], "sha256:" + "b" * 64)

                # Verify persisted inventory was NOT modified
                persisted_inv = json.loads(inv_p.read_text(encoding="utf-8"))
                self.assertEqual(persisted_inv[0]["labels"]["candidate_sha"], "a" * 40)

    def test_rerun_create_rejects_mismatched_manifest_digest(self) -> None:
        """Verify that rerunning with a different manifest_digest on the same release is rejected."""
        import tempfile
        import unittest.mock as mock

        from product_ops.deployment.staging_lifecycle import (
            _terraform_state_paths,
            make_terraform_creation_executor,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            first_time = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)

            cfg1 = dataclasses_replace(
                self.valid_config,
                release_id="odp-manifest-test-001",
                candidate_sha="a" * 40,
                manifest_digest="sha256:" + "b" * 64,
                created_at="2026-08-24T12:00:00Z",
            )
            planned = plan_staging_resources(cfg1, created_at=first_time)
            _, vars_p, _ = _terraform_state_paths(cfg1.release_id, tmp_path)

            executor = make_terraform_creation_executor(
                module_dir=MODULE_DIR,
                state_dir=tmp_path,
                initialize=False,
            )

            with mock.patch("product_ops.deployment.staging_lifecycle._run_terraform"), mock.patch("product_ops.deployment.staging_lifecycle._live_gcloud"):
                executor(cfg1, planned)

                # Same candidate, but different manifest digest
                cfg2 = dataclasses_replace(
                    cfg1,
                    manifest_digest="sha256:" + "f" * 64,
                )
                with self.assertRaises(RuntimeError) as ctx:
                    executor(cfg2, planned)

                self.assertIn("immutable manifest_digest", str(ctx.exception).lower())
                persisted_vars = json.loads(vars_p.read_text(encoding="utf-8"))
                self.assertEqual(persisted_vars["manifest_digest"], "sha256:" + "b" * 64)

    def test_rerun_create_rejects_mismatched_images_or_project(self) -> None:
        """Verify that rerunning with changed container images or project_id is rejected."""
        import tempfile
        import unittest.mock as mock

        from product_ops.deployment.staging_lifecycle import make_terraform_creation_executor

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            first_time = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)

            cfg1 = dataclasses_replace(
                self.valid_config,
                release_id="odp-img-test-001",
                created_at="2026-08-24T12:00:00Z",
            )
            planned = plan_staging_resources(cfg1, created_at=first_time)

            executor = make_terraform_creation_executor(
                module_dir=MODULE_DIR,
                state_dir=tmp_path,
                initialize=False,
            )

            with mock.patch("product_ops.deployment.staging_lifecycle._run_terraform"), mock.patch("product_ops.deployment.staging_lifecycle._live_gcloud"):
                executor(cfg1, planned)

                # Changed api_image
                cfg_api = dataclasses_replace(
                    cfg1,
                    api_image="asia-east1-docker.pkg.dev/proj/repo/api@sha256:" + "9" * 64,
                )
                with self.assertRaises(RuntimeError) as ctx:
                    executor(cfg_api, planned)
                self.assertIn("immutable api_image", str(ctx.exception).lower())

                # Changed web_image
                cfg_web = dataclasses_replace(
                    cfg1,
                    web_image="asia-east1-docker.pkg.dev/proj/repo/web@sha256:" + "8" * 64,
                )
                with self.assertRaises(RuntimeError) as ctx:
                    executor(cfg_web, planned)
                self.assertIn("immutable web_image", str(ctx.exception).lower())

                # Changed project_id
                cfg_proj = dataclasses_replace(
                    cfg1,
                    project_id="other-staging-proj",
                )
                with self.assertRaises(RuntimeError) as ctx:
                    executor(cfg_proj, planned)
                self.assertIn("project_id", str(ctx.exception).lower())

    def test_rerun_create_allows_idempotent_reapply_with_matching_identity(self) -> None:
        """Verify that rerunning create with the exact same immutable identity succeeds idempotently."""
        import tempfile
        import unittest.mock as mock

        from product_ops.deployment.staging_lifecycle import (
            _terraform_state_paths,
            make_terraform_creation_executor,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            first_time = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)

            cfg = dataclasses_replace(
                self.valid_config,
                release_id="odp-idempotent-001",
                created_at="2026-08-24T12:00:00Z",
            )
            planned = plan_staging_resources(cfg, created_at=first_time)
            _, vars_p, _ = _terraform_state_paths(cfg.release_id, tmp_path)

            executor = make_terraform_creation_executor(
                module_dir=MODULE_DIR,
                state_dir=tmp_path,
                initialize=False,
            )

            with mock.patch("product_ops.deployment.staging_lifecycle._run_terraform") as mock_tf, mock.patch("product_ops.deployment.staging_lifecycle._live_gcloud"):
                # First run
                res1 = executor(cfg, planned)
                self.assertTrue(res1)
                # initialize=False: the migration-job apply and the full apply
                self.assertEqual(mock_tf.call_count, 2)

                # Second run with same config and empty created_at
                cfg_rerun = dataclasses_replace(cfg, created_at="")
                res2 = executor(cfg_rerun, planned)
                self.assertTrue(res2)
                self.assertEqual(mock_tf.call_count, 4)

                persisted = json.loads(vars_p.read_text(encoding="utf-8"))
                self.assertEqual(persisted["created_at"], "2026-08-24T12:00:00Z")
                self.assertEqual(persisted["candidate_sha"], cfg.candidate_sha)
                self.assertEqual(persisted["manifest_digest"], cfg.manifest_digest)

    def test_create_runs_the_migration_job_before_applying_the_services(self) -> None:
        """The API refuses an unmigrated database, and Terraform waits for it to start."""
        import tempfile
        import unittest.mock as mock

        from product_ops.deployment.staging_lifecycle import (
            STAGING_MIGRATION_JOB_ADDRESS,
            get_ephemeral_resource_names,
            make_terraform_creation_executor,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg = dataclasses_replace(self.valid_config, release_id="odp-migrate-first-001")
            planned = plan_staging_resources(cfg, created_at=datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC))
            executor = make_terraform_creation_executor(
                module_dir=MODULE_DIR,
                state_dir=Path(tmp_dir),
                initialize=False,
                gcloud_bin="/opt/gcloud",
            )
            calls: list[tuple[str, list[str]]] = []
            with (
                mock.patch(
                    "product_ops.deployment.staging_lifecycle._run_terraform",
                    side_effect=lambda **kw: calls.append(("terraform", list(kw["arguments"]))),
                ),
                mock.patch(
                    "product_ops.deployment.staging_lifecycle._live_gcloud",
                    side_effect=lambda args, **kw: calls.append(("gcloud", [kw["gcloud_bin"], *args])),
                ),
            ):
                executor(cfg, planned)

        job = get_ephemeral_resource_names(cfg.release_id, cfg.project_id, tenant_id=cfg.tenant_id)[
            "cloud_run_migration_job"
        ]
        self.assertEqual([kind for kind, _ in calls], ["terraform", "gcloud", "terraform"])
        self.assertEqual(calls[0][1][0], "apply")
        self.assertIn(f"-target={STAGING_MIGRATION_JOB_ADDRESS}", calls[0][1])
        self.assertEqual(
            calls[1][1],
            [
                "/opt/gcloud", "run", "jobs", "execute", job,
                f"--region={cfg.region}", f"--project={cfg.project_id}", "--wait", "--quiet",
            ],
        )
        self.assertEqual(calls[2][1][0], "apply")
        self.assertFalse(any(arg.startswith("-target=") for arg in calls[2][1]))

    def test_create_imports_the_exact_held_snapshot_and_resumes_on_a_fresh_runner(self) -> None:
        from hashlib import sha256
        from io import BytesIO
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        cfg = dataclasses_replace(
            self.valid_config, release_id="odp-full-snapshot-001",
            cloud_sql_service_account_email="sql@example.invalid", release_profile="core-ops",
        )
        names = lifecycle.get_ephemeral_resource_names(cfg.release_id, cfg.project_id, tenant_id=cfg.tenant_id)
        target = {
            "release_id": cfg.release_id,
            "staging_project_id": cfg.project_id,
            "staging_cloud_sql_instance": cfg.cloud_sql_instance_name,
            "staging_database_name": names["database_name"],
            "staging_database_user": names["database_user"],
            "staging_data_bucket": names["bucket_name"],
            "staging_tenant_id": names["tenant_id"],
        }
        tenant = names["tenant_id"]
        dump = (
            f"COPY core.tenants (tenant_id) FROM stdin;\n{tenant}\n\\.\n"
            "COPY core.stores (tenant_id) FROM stdin;\n" + f"{tenant}\n" * 10 + "\\.\n"
            "COPY odp_runtime.durable_documents (doc_id) FROM stdin;\nnative-document\n\\.\n"
        ).encode()
        digest = sha256(dump).hexdigest()
        pointer = {
            "id": "frozen-source", "uri": "gs://snapshots-taiwan/frozen/release.sql",
            "object_generation": 11, "content_sha256": f"sha256:{digest}",
            "data_contract_digest": "sha256:" + "c" * 64, "masked": True,
        }
        staged_key = f"rehearsal/{cfg.release_id}/snapshot-{digest}.sql"
        staged_uri = f"gs://{names['bucket_name']}/{staged_key}"
        expected_context = {
            "uri": staged_uri, "fileType": "SQL", "database": names["database_name"],
            "importUser": names["database_user"],
        }
        source = Mock()
        source.open.side_effect = lambda *_args, **_kwargs: BytesIO(dump)
        held = Mock(generation=23, metageneration=1, content_encoding=None)
        held.rewrite.side_effect = [("continuation", 9, len(dump)), (None, len(dump), len(dump))]
        held.open.side_effect = lambda *_args, **_kwargs: BytesIO(dump)
        source_bucket = Mock()
        source_bucket.blob.return_value = source
        held_bucket = Mock()
        held_bucket.blob.return_value = held
        client = Mock()
        client.bucket.side_effect = {"snapshots-taiwan": source_bucket, names["bucket_name"]: held_bucket}.__getitem__

        events = []
        stored = {}
        import_context = {**expected_context, "database": "different-release"}
        operation_visible = True
        prefix = f"oday-plus/ephemeral-staging/{cfg.release_id}"
        bundle_uri = f"gs://isolated-recovery/{prefix}/bundle"

        def gcloud(argv, **_kwargs):
            events.append(tuple(argv))
            if argv[:3] == ["storage", "cp", "--no-clobber"]:
                stored.setdefault(argv[4], Path(argv[3]).read_bytes())
                return ""
            if argv[:3] == ["storage", "objects", "describe"]:
                return "41" if argv[3] in stored else ""
            if argv[:2] == ["storage", "ls"]:
                return "\n".join(uri for uri in stored if uri.startswith(argv[2][:-1]))
            if argv[:3] == ["sql", "import", "sql"]:
                return "op-staging-001"
            if argv[:3] in (["sql", "operations", "describe"], ["sql", "operations", "list"]):
                operation = {
                    "name": "op-staging-001", "operationType": "IMPORT", "status": "DONE", "targetProject": cfg.project_id,
                    "targetId": cfg.cloud_sql_instance_name, "importContext": import_context,
                    "insertTime": datetime.now(UTC).isoformat(),
                }
                if argv[2] == "list":
                    return json.dumps([operation] if operation_visible else [])
                return json.dumps(operation)
            return ""

        def read_stored(argv, **_kwargs):
            assert argv[:3] == ["gcloud", "storage", "cat"] and argv[3].endswith("#41")
            return SimpleNamespace(returncode=0, stdout=stored[argv[3][:-3]])

        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "original"
            planned = lifecycle.plan_staging_resources(cfg, created_at=datetime.now(UTC))

            def make_executor(path, run_attempt):
                return lifecycle.make_terraform_creation_executor(
                    module_dir=MODULE_DIR, state_dir=path, initialize=False, admitted_snapshot=pointer,
                    backend_bucket="isolated-backend-test", backend_prefix=prefix,
                    recovery_bundle_uri=bundle_uri, run_attempt=run_attempt,
                )

            executor = make_executor(state, "123-1")
            with (
                patch.object(lifecycle, "_run_terraform", side_effect=lambda **kw: events.append(tuple(kw["arguments"]))),
                patch.object(lifecycle, "_terraform_output_values", return_value=target),
                patch.object(lifecycle, "_terraform_state_pull", side_effect=[None, {}, {}, {}, {}, {}, {}]),
                patch.object(lifecycle, "_live_gcloud", side_effect=gcloud),
                patch.object(lifecycle.subprocess, "run", side_effect=read_stored),
                patch("google.cloud.storage.Client", return_value=client),
            ):
                with self.assertRaisesRegex(lifecycle.ReleaseIdentityConflict, "Taiwan residency"):
                    executor(dataclasses_replace(cfg, region="us-central1"), planned)
                self.assertEqual(events, [])
                with self.assertRaises(lifecycle.ReleaseStateUnverifiable):
                    executor(cfg, planned)
                marker_path = lifecycle._lifecycle_state_path(cfg.release_id, state)
                checkpoint = json.loads(marker_path.read_text())["snapshot_import"]
                self.assertEqual(checkpoint["status"], "submitted")
                self.assertEqual(checkpoint["operation"], "op-staging-001")
                self.assertTrue(held.temporary_hold)
                self.assertTrue(all(any(a.startswith("-target=") for a in item) for item in events if item[0] == "apply"))

                # Simulate a runner lost before persisting the returned operation id.
                del stored[next(uri for uri in stored if "/snapshot-import-123-1-submitted-" in uri)]
                import_context = expected_context
                foreign = Path(directory) / "foreign-run"
                with self.assertRaisesRegex(lifecycle.ReleaseStateUnverifiable, "no same-run"):
                    make_executor(foreign, "456-2")(cfg, planned)
                self.assertEqual(list(foreign.iterdir()), [])
                completed_uri = f"{bundle_uri}/staging-terraform-outputs.json"
                stored[completed_uri] = b"{}"
                completed = Path(directory) / "created-runner"
                with self.assertRaisesRegex(lifecycle.ReleaseStateUnverifiable, "create bundle already exists"):
                    make_executor(completed, "123-2")(cfg, planned)
                self.assertEqual(list(completed.iterdir()), [])
                del stored[completed_uri]
                tfvars_uri = next(uri for uri in stored if uri.endswith(".tfvars.json"))
                original_tfvars = stored[tfvars_uri]
                stored[tfvars_uri] += b" "
                invalid = Path(directory) / "invalid-sidecar"
                with self.assertRaisesRegex(lifecycle.ReleaseStateUnverifiable, "sidecar bytes changed"):
                    make_executor(invalid, "123-2")(cfg, planned)
                self.assertEqual(list(invalid.iterdir()), [])
                stored[tfvars_uri] = original_tfvars
                state = Path(directory) / "fresh-runner"
                executor = make_executor(state, "123-2")
                executor(cfg, planned)
                marker_path = lifecycle._lifecycle_state_path(cfg.release_id, state)
                checkpoint = json.loads(marker_path.read_text())["snapshot_import"]
                self.assertEqual(checkpoint["status"], "imported")
                self.assertTrue(checkpoint["hold_released"])

                later = Path(directory) / "released-runner"
                # A new owner hold after release is outside this operation.
                held.temporary_hold = True
                held.metageneration = 3
                make_executor(later, "123-3")(cfg, planned)
                self.assertTrue(held.temporary_hold)
                self.assertEqual(sum(
                    event[:3] == ("storage", "cp", "--no-clobber") and "/snapshot-import-123-3-released-" in event[4]
                    for event in events
                ), 1)

                checkpoint.pop("operation")
                checkpoint.pop("hold_released")
                checkpoint["status"] = "submitting"
                lifecycle._write_lifecycle_state(
                    cfg.release_id, state, status="creating", outputs=target, snapshot_import=checkpoint,
                )
                completed_events = len(events)
                operation_visible = False
                held.temporary_hold = True
                held.metageneration = checkpoint["destination_metageneration"]
                with self.assertRaisesRegex(lifecycle.ReleaseStateUnverifiable, "outcome is unknown"):
                    executor(cfg, planned)
                destroy = lifecycle.make_terraform_deletion_executor(
                    cfg.release_id, module_dir=MODULE_DIR, state_dir=state, initialize=False,
                )
                with self.assertRaisesRegex(lifecycle.ReleaseStateUnverifiable, "before destroying"):
                    destroy({})
                self.assertEqual([event[:3] for event in events[completed_events:]], [("sql", "operations", "list")])

        self.assertIn(f"-target={lifecycle.STAGING_SQL_BUCKET_ACCESS_ADDRESS}", events[0])
        self.assertEqual(sum(event[:3] == ("run", "jobs", "execute") for event in events), 1)
        self.assertEqual(sum(event[:3] == ("sql", "import", "sql") for event in events), 1)
        actual_import = next(event for event in events if event[:3] == ("sql", "import", "sql"))
        pending_write = next(event for event in events if event[:3] == ("storage", "cp", "--no-clobber")
                             and "/snapshot-import-123-1-submitting-" in event[4])
        self.assertLess(events.index(pending_write), events.index(actual_import))
        self.assertEqual(actual_import[3:7], (
            cfg.cloud_sql_instance_name, staged_uri, f"--database={names['database_name']}",
            f"--user={names['database_user']}",
        ))
        applies = [event for event in events if event[0] == "apply"]
        self.assertEqual(len(applies), 3)
        self.assertTrue(all(not any(arg.startswith("-target=") for arg in event) for event in applies[1:]))
        source_bucket.blob.assert_called_once_with("frozen/release.sql", generation=11)
        self.assertEqual(held.rewrite.call_count, 2)
        self.assertEqual(held.rewrite.call_args.kwargs["if_generation_match"], 0)
        self.assertEqual(held.rewrite.call_args.kwargs["if_source_generation_match"], 11)
        held.patch.assert_called_once_with(if_generation_match=23, if_metageneration_match=1)

    def test_snapshot_dump_rejects_tenant_scope_and_commands_before_import(self) -> None:
        from hashlib import sha256
        from io import BytesIO

        from product_ops.deployment.staging_snapshot import validate_staging_snapshot_sql

        tenant = "00000000-0000-0000-0000-000000000123"
        dump = (
            f"COPY core.tenants (tenant_id) FROM stdin;\n{tenant}\n\\.\n"
            "COPY core.stores (tenant_id) FROM stdin;\n" + f"{tenant}\n" * 10 + "\\.\n"
            "COPY odp_runtime.durable_documents (doc_id) FROM stdin;\nnative-document\n\\.\n"
        ).encode()
        for payload in (
            dump + b"CREATE TABLE anything(id integer);\n",
            dump + b"COPY identity.accounts (account_id) FROM stdin;\nvalue\n\\.\n",
            dump.replace(tenant.encode(), b"00000000-0000-0000-0000-000000000456"),
            dump.replace(b"\n\\.\n", b"\\\n\\.\n"),
            b"-- disallowed CR\rSELECT current_user;\n" + dump,
        ):
            with self.subTest(payload_type=len(payload)), self.assertRaises(RuntimeError):
                validate_staging_snapshot_sql(
                    BytesIO(payload), tenant_id=tenant, content_sha256=f"sha256:{sha256(payload).hexdigest()}",
                )
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            validate_staging_snapshot_sql(BytesIO(dump), tenant_id=tenant, content_sha256="sha256:" + "0" * 64)

    def test_partial_apply_snapshot_outputs_depend_on_already_created_resources(self) -> None:
        outputs = (MODULE_DIR / "outputs.tf").read_text(encoding="utf-8")
        expressions = {
            "release_id": "depends_on = [terraform_data.staging_ownership]",
            "staging_project_id": "google_sql_database.staging.project",
            "staging_cloud_sql_instance": "google_sql_database.staging.instance",
            "staging_tenant_id": "depends_on = [terraform_data.staging_ownership]",
        }
        for name, expression in expressions.items():
            with self.subTest(output=name):
                body = re.search(rf'output "{name}" \{{([^}}]*)\}}', outputs)
                self.assertIsNotNone(body)
                self.assertIn(expression, body.group(1))

    def test_create_does_not_apply_the_services_when_the_migration_fails(self) -> None:
        import tempfile
        import unittest.mock as mock

        from product_ops.deployment.staging_lifecycle import make_terraform_creation_executor

        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg = dataclasses_replace(self.valid_config, release_id="odp-migrate-fails-001")
            planned = plan_staging_resources(cfg, created_at=datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC))
            executor = make_terraform_creation_executor(
                module_dir=MODULE_DIR, state_dir=Path(tmp_dir), initialize=False
            )
            with (
                mock.patch("product_ops.deployment.staging_lifecycle._run_terraform") as run_tf,
                mock.patch(
                    "product_ops.deployment.staging_lifecycle._live_gcloud",
                    side_effect=RuntimeError("gcloud run jobs execute failed with exit status 1"),
                ) as cloud,
                mock.patch("product_ops.deployment.staging_lifecycle.time.sleep") as sleep,
                self.assertRaises(RuntimeError),
            ):
                executor(cfg, planned)
        self.assertEqual(run_tf.call_count, 1)
        self.assertEqual(cloud.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_create_retries_a_migration_refused_while_its_grants_propagate(self) -> None:
        import tempfile
        import unittest.mock as mock

        from product_ops.deployment.staging_lifecycle import make_terraform_creation_executor

        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg = dataclasses_replace(self.valid_config, release_id="odp-migrate-retry-001")
            planned = plan_staging_resources(cfg, created_at=datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC))
            executor = make_terraform_creation_executor(
                module_dir=MODULE_DIR, state_dir=Path(tmp_dir), initialize=False
            )
            with (
                mock.patch("product_ops.deployment.staging_lifecycle._run_terraform") as run_tf,
                mock.patch(
                    "product_ops.deployment.staging_lifecycle._live_gcloud",
                    side_effect=[RuntimeError("cloudsql connect refused"), ""],
                ) as cloud,
                mock.patch("product_ops.deployment.staging_lifecycle.time.sleep") as sleep,
            ):
                executor(cfg, planned)
        self.assertEqual(cloud.call_count, 2)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(run_tf.call_count, 2)

    def test_live_egress_readback_follows_the_dev_release_rule(self) -> None:
        from product_ops.deployment.staging_lifecycle import _live_cloud_run_egress

        annotation = "run.googleapis.com/vpc-access-egress"
        # gcloud describe returns the v1 shape: egress is an annotation.
        service_v1 = {"spec": {"template": {"metadata": {"annotations": {annotation: "all-traffic"}},
                                            "spec": {"containers": [{"image": "x"}]}}}}
        job_v1 = {"spec": {"template": {"metadata": {"annotations": {annotation: "all-traffic"}}}}}
        job_v2 = {"template": {"template": {"vpcAccess": {"egress": "ALL_TRAFFIC"}}}}
        for payload in (service_v1, job_v1, job_v2):
            self.assertEqual(_live_cloud_run_egress(payload, field_name="egress"), "ALL_TRAFFIC")
        private = {"spec": {"template": {"metadata": {"annotations": {annotation: "private-ranges-only"}}}}}
        self.assertEqual(_live_cloud_run_egress(private, field_name="egress"), "PRIVATE_RANGES_ONLY")
        with self.assertRaisesRegex(RuntimeError, "missing"):
            _live_cloud_run_egress({"spec": {"template": {}}}, field_name="egress")
        with self.assertRaisesRegex(RuntimeError, "not a recognised"):
            _live_cloud_run_egress({"metadata": {"annotations": {annotation: "everything"}}}, field_name="egress")
        contradictory = {**job_v1, "template": {"template": {"vpcAccess": {"egress": "PRIVATE_RANGES_ONLY"}}}}
        with self.assertRaisesRegex(RuntimeError, "contradictory"):
            _live_cloud_run_egress(contradictory, field_name="egress")

    def test_create_conflict_does_not_trigger_failure_cleanup_of_existing_release(self) -> None:
        """Verify that a rejected create rerun due to immutable identity conflict does NOT destroy existing release."""
        cleaned: list[str] = []

        def failing_creator(cfg: StagingConfig, res: Any) -> bool:
            raise RuntimeError(
                "Existing release state conflict for 'odp-safe-001': "
                "Existing release state has immutable candidate_sha 'a'*40; rerun with candidate_sha 'e'*40 is rejected."
            )

        def mock_cleaner(res: Mapping[str, Any]) -> bool:
            cleaned.append(str(res.get("id")))
            return True

        receipt = create_ephemeral_staging(
            self.valid_config,
            dry_run=False,
            creation_executor=failing_creator,
            cleanup_executor=mock_cleaner,
        )

        self.assertFalse(receipt.success)
        self.assertFalse(receipt.remediation_required)
        self.assertEqual(cleaned, [])  # Cleanup executor MUST NOT be invoked!
        self.assertIn("conflict", receipt.remediation_notes.lower())

    def test_cli_create_dry_run_rejects_immutable_identity_conflict(self) -> None:
        """Verify that CLI create --dry-run rejects mismatched immutable identity if state exists."""
        import tempfile

        from product_ops.deployment.staging_lifecycle import (
            _terraform_state_paths,
            generate_tfvars,
            main,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rel_id = "odp-cli-conflict-001"

            # Create existing tfvars with candidate_sha 'a'*40
            _, vars_p, _ = _terraform_state_paths(rel_id, tmp_path)
            cfg1 = dataclasses_replace(
                self.valid_config,
                release_id=rel_id,
                candidate_sha="a" * 40,
                manifest_digest="sha256:" + "b" * 64,
                created_at="2026-08-24T12:00:00Z",
            )
            vars_p.write_text(json.dumps(generate_tfvars(cfg1), indent=2), encoding="utf-8")

            # Run CLI create in dry-run with candidate_sha 'e'*40
            argv = [
                "create",
                "--release-id", rel_id,
                "--candidate-sha", "e" * 40,
                "--manifest-digest", "sha256:" + "b" * 64,
                "--project-id", "oday-staging-proj",
                "--api-image", self.valid_config.api_image,
                "--web-image", self.valid_config.web_image,
                "--worker-image", self.valid_config.worker_image,
                "--scheduler-image", self.valid_config.scheduler_image,
                "--owner-task-id", "ODP-EPHEMERAL-STAGING-IAC-001",
                "--release-profile", "full",
                "--state-dir", str(tmp_path),
                "--dry-run",
            ]
            exit_code = main(argv)
            self.assertEqual(exit_code, 1)

    def test_validate_immutable_release_identity_direct_cases(self) -> None:
        """Direct unit tests for validate_immutable_release_identity."""
        import tempfile

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths, generate_tfvars

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            rel_id = "odp-direct-val-001"

            # Non-existent state dir returns no errors
            self.assertEqual(validate_immutable_release_identity(self.valid_config, tmp_path / "nonexistent"), [])

            # Write tfvars
            _, vars_p, inv_p = _terraform_state_paths(rel_id, tmp_path)
            cfg_base = dataclasses_replace(
                self.valid_config,
                release_id=rel_id,
                candidate_sha="a" * 40,
                manifest_digest="sha256:" + "b" * 64,
                created_at="2026-08-24T12:00:00Z",
            )
            vars_p.write_text(json.dumps(generate_tfvars(cfg_base), indent=2), encoding="utf-8")

            # Matching config -> empty errors
            self.assertEqual(validate_immutable_release_identity(cfg_base, tmp_path), [])

            # Mismatched candidate_sha
            cfg_bad_sha = dataclasses_replace(cfg_base, candidate_sha="f" * 40)
            errs = validate_immutable_release_identity(cfg_bad_sha, tmp_path)
            self.assertTrue(any("candidate_sha" in e for e in errs))

            # Mismatched manifest_digest
            cfg_bad_md = dataclasses_replace(cfg_base, manifest_digest="sha256:" + "9" * 64)
            errs = validate_immutable_release_identity(cfg_bad_md, tmp_path)
            self.assertTrue(any("manifest_digest" in e for e in errs))

            # Mismatched created_at
            cfg_bad_created = dataclasses_replace(cfg_base, created_at="2026-08-24T15:00:00Z")
            errs = validate_immutable_release_identity(cfg_bad_created, tmp_path)
            self.assertTrue(any("authoritative created_at" in e for e in errs))

    def test_tenant_and_owner_punctuation_normalization_and_labels(self) -> None:
        from product_ops.deployment.staging_lifecycle import (
            bounded_label_value,
            tenant_label_value,
        )

        cfg = dataclasses_replace(
            self.valid_config,
            tenant_id="custom_tenant",
            owner_task_id="ODP_TASK_001",
        )

        # 1. Config validation passes
        self.assertEqual(validate_staging_config(cfg), [])

        # 2. Label generation preserves underscores
        labels = generate_staging_labels(
            release_id=cfg.release_id,
            candidate_sha=cfg.candidate_sha,
            manifest_digest=cfg.manifest_digest,
            owner_task_id=cfg.owner_task_id,
            tenant_id=cfg.tenant_id,
        )
        self.assertEqual(labels["tenant"], "custom_tenant")
        self.assertEqual(labels["owner_task"], "odp_task_001")
        self.assertEqual(bounded_label_value("custom_tenant"), "custom_tenant")
        self.assertEqual(bounded_label_value("ODP_TASK_001"), "odp_task_001")
        self.assertEqual(tenant_label_value("custom_tenant"), "custom_tenant")

        # 3. Planned resources have consistent tenant and owner labels
        planned = plan_staging_resources(cfg)
        for r in planned:
            self.assertEqual(r.labels["tenant"], "custom_tenant")
            self.assertEqual(r.labels["owner_task"], "odp_task_001")

        # 4. TFVars generation retains exact tenant_id and owner_task_id
        tfvars = generate_tfvars(cfg, created_at=datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC))
        self.assertEqual(tfvars["tenant_id"], "custom_tenant")
        self.assertEqual(tfvars["owner_task_id"], "ODP_TASK_001")

    def test_created_at_future_timestamp_guard(self) -> None:
        # Future timestamp in config validation
        future_cfg = dataclasses_replace(self.valid_config, created_at="2099-01-01T00:00:00Z")
        now_dt = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)
        errs = validate_staging_config(future_cfg, now=now_dt)
        self.assertTrue(any("cannot be in the future" in e for e in errs))

        # generate_tfvars rejects future created_at
        with self.assertRaises(ValueError) as ctx:
            generate_tfvars(future_cfg, now=now_dt)
        self.assertIn("cannot be in the future", str(ctx.exception))


class DefaultTenantTfvarsContractTests(unittest.TestCase):
    """Regression cover for the default (no explicit tenant) create path.

    ``generate_tfvars`` used to emit ``tenant_id: ""`` whenever ``--tenant-id``
    was omitted, which is the CLI default. The module's ``tenant_id`` validation
    only accepted null or a valid identifier, so every normal live create failed
    closed with "Invalid value for variable" before provisioning anything.
    """

    def setUp(self) -> None:
        self.release_id = "odp-20260824-001"
        self.config = StagingConfig(
            release_id=self.release_id,
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            project_id="oday-staging-proj",
            kms_key_id="projects/oday-staging-proj/locations/asia-east1/keyRings/staging/cryptoKeys/release",
            deployer_service_account_email="deployer@oday-staging-proj.iam.gserviceaccount.com",
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )

    def test_default_tfvars_tenant_is_never_empty(self) -> None:
        self.assertEqual(self.config.tenant_id, "")

        tfvars = generate_tfvars(self.config)

        self.assertNotEqual(tfvars["tenant_id"], "")
        self.assertEqual(tfvars["tenant_id"], derive_release_tenant_id(self.release_id))
        self.assertIsNotNone(TENANT_ID_PATTERN.fullmatch(tfvars["tenant_id"]))

    def test_default_tfvars_satisfy_module_variable_validations(self) -> None:
        tfvars = generate_tfvars(self.config)

        self.assertEqual(validate_tfvars_against_module(tfvars, MODULE_DIR), [])

    def test_empty_tenant_tfvars_would_be_caught_by_module_contract(self) -> None:
        """The module tolerates an empty tenant, but tfvars must still pin one."""
        declarations = parse_module_variables((MODULE_DIR / "variables.tf").read_text(encoding="utf-8"))

        tenant_declaration = declarations["tenant_id"]
        self.assertTrue(tenant_declaration["allows_null"])
        self.assertTrue(tenant_declaration["allows_empty"])
        self.assertTrue(tenant_declaration["patterns"])

        # An empty string does not satisfy the declared identifier pattern, which
        # is exactly why the producer must resolve it before writing tfvars.
        for pattern in tenant_declaration["patterns"]:
            self.assertIsNone(re.search(pattern, ""))

    def test_module_contract_rejects_a_producer_that_drops_the_tenant(self) -> None:
        """validate_module_contract must fail if generate_tfvars regresses."""
        import product_ops.deployment.staging_lifecycle as lifecycle

        original = lifecycle.generate_tfvars

        def empty_tenant_tfvars(*args: Any, **kwargs: Any) -> dict[str, Any]:
            tfvars = original(*args, **kwargs)
            tfvars["tenant_id"] = ""
            return tfvars

        lifecycle.generate_tfvars = empty_tenant_tfvars
        try:
            errors = lifecycle.validate_module_contract(MODULE_DIR)
        finally:
            lifecycle.generate_tfvars = original

        self.assertTrue(
            any("release-derived tenant_id" in err for err in errors),
            f"module contract did not catch an empty generated tenant_id: {errors}",
        )

    def test_variable_parser_ignores_comments_and_quoted_braces(self) -> None:
        sample = """
variable "with_comment" {
  type = string
  # a comment with a brace { and a lone quote "
  // another } comment
  default = "x"

  validation {
    condition     = can(regex("^[a-z]+$", var.with_comment))
    error_message = "bad"
  }
}

variable "after_comment" {
  type = string
}
"""
        declarations = parse_module_variables(sample)

        self.assertEqual(set(declarations), {"with_comment", "after_comment"})
        self.assertEqual(declarations["with_comment"]["patterns"], ["^[a-z]+$"])
        self.assertTrue(declarations["with_comment"]["has_default"])
        self.assertFalse(declarations["after_comment"]["has_default"])

    def test_missing_required_variable_is_reported(self) -> None:
        tfvars = generate_tfvars(self.config)
        tfvars.pop("kms_key_id")

        errors = validate_tfvars_against_module(tfvars, MODULE_DIR)

        self.assertTrue(any("kms_key_id" in err for err in errors), errors)

    def test_undeclared_tfvars_key_is_reported(self) -> None:
        tfvars = generate_tfvars(self.config)
        tfvars["not_a_module_variable"] = "x"

        errors = validate_tfvars_against_module(tfvars, MODULE_DIR)

        self.assertTrue(any("not_a_module_variable" in err for err in errors), errors)

    def test_derived_tenant_is_deterministic_and_release_scoped(self) -> None:
        first = derive_release_tenant_id(self.release_id)
        second = derive_release_tenant_id(self.release_id)
        other = derive_release_tenant_id("odp-20260824-002")

        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        # The value the runtime's PostgreSQL UUID tenant columns accept.
        self.assertEqual(first, "cba32f7e-2135-5b95-83b7-7daec13fc2b8")
        self.assertEqual(str(uuid.UUID(first)), first)

    def test_derived_tenant_is_lowercase_rfc4122_uuidv5_for_every_release_shape(self) -> None:
        for release_id in (
            self.release_id,
            "REL_1.0",
            "Odp.Release_2026-11-16",
            "a.b",
            "odp-" + "x" * 124,  # the 128-character maximum
            "ODP_" + "Y" * 124,
        ):
            with self.subTest(release_id=release_id):
                derived = derive_release_tenant_id(release_id)
                self.assertEqual(derived, expected_release_tenant(release_id))
                self.assertEqual(len(derived), 36)
                self.assertRegex(derived, UUID_LOWER_PATTERN)
                self.assertEqual(uuid.UUID(derived).version, 5)
                self.assertIsNotNone(TENANT_ID_PATTERN.fullmatch(derived))
                # Labels carry the tenant verbatim, no second hashing round.
                labels = generate_staging_labels(
                    release_id=release_id,
                    candidate_sha="a" * 40,
                    manifest_digest="sha256:" + "b" * 64,
                    owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
                )
                self.assertEqual(labels["tenant"], derived)
        # The raw release id is hashed: case and punctuation stay distinct.
        self.assertNotEqual(derive_release_tenant_id("REL_1.0"), derive_release_tenant_id("rel-1-0"))
        self.assertNotEqual(
            derive_release_tenant_id("odp-" + "x" * 124), derive_release_tenant_id("odp-" + "x" * 123 + "y")
        )

    def test_blank_release_derives_no_tenant(self) -> None:
        for release_id in ("", " ", "\t\n"):
            with self.subTest(release_id=release_id):
                self.assertEqual(derive_release_tenant_id(release_id), "")

    def test_derived_tenant_satisfies_module_validation_for_long_release(self) -> None:
        long_release = "odp-" + "x" * 124
        long_config = dataclasses_replace(self.config, release_id=long_release)
        tfvars = generate_tfvars(long_config)
        self.assertEqual(tfvars["tenant_id"], expected_release_tenant(long_release))
        self.assertEqual(validate_tfvars_against_module(tfvars, MODULE_DIR), [])

    def test_legacy_tenant_tfvars_still_validate_and_stay_immutable(self) -> None:
        """Releases created before UUIDv5 recorded tenant-<slug>-<hash> explicitly."""
        import tempfile

        legacy_tenant = f"tenant-{self.release_id}-{compute_release_hash(self.release_id)}"
        legacy = dataclasses_replace(self.config, tenant_id=legacy_tenant)
        tfvars = generate_tfvars(legacy)
        self.assertEqual(tfvars["tenant_id"], legacy_tenant)
        # cleanup/hold destroy and plan with the recorded tfvars: still accepted.
        self.assertEqual(validate_tfvars_against_module(tfvars, MODULE_DIR), [])
        self.assertIsNotNone(TENANT_ID_PATTERN.fullmatch(legacy_tenant))
        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            (state_root / f"{self.release_id}.tfvars.json").write_text(json.dumps(tfvars), encoding="utf-8")
            # The recorded legacy tenant passed back explicitly is the same release.
            self.assertEqual(validate_immutable_release_identity(legacy, state_root), [])
            # Silently re-deriving a different (UUID) tenant is a tenant change.
            errors = validate_immutable_release_identity(self.config, state_root)
            self.assertTrue(any("immutable tenant_id" in err for err in errors), errors)

    def test_tenant_resolution_is_shared_by_every_layer(self) -> None:
        derived = derive_release_tenant_id(self.release_id)

        tfvars = generate_tfvars(self.config)
        names = get_ephemeral_resource_names(self.release_id, self.config.project_id)
        labels = generate_staging_labels(
            release_id=self.release_id,
            candidate_sha=self.config.candidate_sha,
            manifest_digest=self.config.manifest_digest,
            owner_task_id=self.config.owner_task_id,
        )

        self.assertEqual(tfvars["tenant_id"], derived)
        self.assertEqual(names["tenant_id"], derived)
        self.assertEqual(labels["tenant"], derived)
        self.assertEqual(resolve_tenant_id(self.release_id), derived)
        self.assertEqual(resolve_tenant_id(self.release_id, "explicit-tenant"), "explicit-tenant")

    def test_default_tenant_rerun_is_idempotent_and_tenant_change_is_rejected(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            tfvars_path = state_root / "odp-20260824-001.tfvars.json"
            tfvars_path.write_text(json.dumps(generate_tfvars(self.config)), encoding="utf-8")

            # Same release, tenant still omitted: resolves to the recorded tenant.
            self.assertEqual(validate_immutable_release_identity(self.config, state_root), [])

            # Re-supplying the derived tenant explicitly is still the same tenant.
            same = dataclasses_replace(self.config, tenant_id=derive_release_tenant_id(self.release_id))
            self.assertEqual(validate_immutable_release_identity(same, state_root), [])

            # Switching to a different tenant on an existing release is rejected.
            switched = dataclasses_replace(self.config, tenant_id="other-tenant")
            errors = validate_immutable_release_identity(switched, state_root)
            self.assertTrue(any("immutable tenant_id" in err for err in errors), errors)


class UnverifiableReleaseStateTests(unittest.TestCase):
    """Existing release state that cannot be parsed must fail closed.

    A swallowed parse error made ``validate_immutable_release_identity`` return
    ``[]``, which reads as "nothing provisioned yet". The live apply then failed
    on the same unreadable file and ``create_ephemeral_staging`` ran failure-path
    cleanup against the exact labels of the release that was already there.
    """

    def setUp(self) -> None:
        self.release_id = "odp-unreadable-001"
        self.config = StagingConfig(
            release_id=self.release_id,
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            project_id="oday-staging-proj",
            region="asia-east1",
            cloud_sql_instance_name="oday-staging-pg",
            cloud_sql_connection_name="oday-staging-proj:asia-east1:oday-staging-pg",
            network_name="oday-staging-vpc",
            subnetwork_name="oday-staging-subnet",
            kms_key_id="projects/oday-staging-proj/locations/asia-east1/keyRings/staging/cryptoKeys/release",
            deployer_service_account_email="deployer@oday-staging-proj.iam.gserviceaccount.com",
            api_image="asia-east1-docker.pkg.dev/proj/repo/api@sha256:" + "c" * 64,
            web_image="asia-east1-docker.pkg.dev/proj/repo/web@sha256:" + "d" * 64,
            ttl_hours=24,
            created_at="2026-08-24T12:00:00Z",
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )
        self.now = datetime(2026, 8, 24, 13, 0, 0, tzinfo=UTC)

    def test_unparsable_tfvars_is_an_identity_error_not_an_empty_result(self) -> None:
        import tempfile

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        for payload in ("{ this is not json", '"a string"', "[]", "null"):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmpdir:
                state_root = Path(tmpdir)
                _, vars_p, _ = _terraform_state_paths(self.release_id, state_root)
                vars_p.write_text(payload, encoding="utf-8")

                errors = validate_immutable_release_identity(self.config, state_root)
                self.assertTrue(errors, f"{payload!r} must not validate as 'no existing release'")
                self.assertTrue(
                    all(err.startswith(UNVERIFIABLE_STATE_PREFIX) for err in errors),
                    errors,
                )

    def test_unparsable_inventory_is_an_identity_error(self) -> None:
        import tempfile

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            _, vars_p, inv_p = _terraform_state_paths(self.release_id, state_root)
            vars_p.write_text(json.dumps(generate_tfvars(self.config)), encoding="utf-8")
            inv_p.write_text("{not json at all", encoding="utf-8")

            errors = validate_immutable_release_identity(self.config, state_root)
            self.assertTrue(errors)
            self.assertTrue(any(err.startswith(UNVERIFIABLE_STATE_PREFIX) for err in errors), errors)
            self.assertTrue(any("inventory file" in err for err in errors), errors)

    def test_readable_matching_state_still_validates_clean(self) -> None:
        import tempfile

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            _, vars_p, _ = _terraform_state_paths(self.release_id, state_root)
            vars_p.write_text(json.dumps(generate_tfvars(self.config)), encoding="utf-8")
            self.assertEqual(validate_immutable_release_identity(self.config, state_root), [])

    def test_creation_executor_raises_a_typed_unverifiable_conflict(self) -> None:
        import tempfile

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            _, vars_p, _ = _terraform_state_paths(self.release_id, state_root)
            vars_p.write_text("{ corrupt", encoding="utf-8")

            executor = make_terraform_creation_executor(
                module_dir=MODULE_DIR,
                state_dir=state_root,
                terraform_bin="/bin/true",
                initialize=False,
            )
            planned = plan_staging_resources(
                self.config,
                created_at=datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC),
                now=self.now,
            )
            with self.assertRaises(ReleaseStateUnverifiable) as ctx:
                executor(self.config, planned)
            self.assertIn("Existing release state conflict", str(ctx.exception))
            self.assertTrue(issubclass(ReleaseStateUnverifiable, ReleaseIdentityConflict))
            # The corrupt file is evidence for the operator and must survive.
            self.assertEqual(vars_p.read_text(encoding="utf-8"), "{ corrupt")

    def test_unreadable_state_create_preserves_release_and_never_cleans_up(self) -> None:
        import tempfile

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            state_p, vars_p, inv_p = _terraform_state_paths(self.release_id, state_root)
            state_p.write_text('{"live": "terraform state"}', encoding="utf-8")
            vars_p.write_text("{ corrupt", encoding="utf-8")

            cleaned: list[str] = []

            receipt = create_ephemeral_staging(
                self.config,
                dry_run=False,
                now=self.now,
                creation_executor=make_terraform_creation_executor(
                    module_dir=MODULE_DIR,
                    state_dir=state_root,
                    terraform_bin="/bin/true",
                    initialize=False,
                ),
                cleanup_executor=lambda res: cleaned.append(str(res.get("id"))) or True,
            )

            self.assertFalse(receipt.success)
            # The whole point: no exact-label cleanup of the existing release.
            self.assertEqual(cleaned, [])
            self.assertNotIn("failure_cleanup_receipt", receipt.metadata)
            self.assertTrue(receipt.metadata.get("existing_release_state_preserved"))
            self.assertTrue(receipt.metadata.get("release_state_unverifiable"))
            # Unreadable state is not a clean refusal; a human has to look at it.
            self.assertTrue(receipt.remediation_required)
            self.assertIn("preserved", receipt.remediation_notes.lower())
            # Existing state files are untouched and no new tfvars was written.
            self.assertEqual(state_p.read_text(encoding="utf-8"), '{"live": "terraform state"}')
            self.assertEqual(vars_p.read_text(encoding="utf-8"), "{ corrupt")
            self.assertFalse(inv_p.exists())

    def test_plain_identity_conflict_stays_remediation_free(self) -> None:
        cleaned: list[str] = []

        def conflicting_creator(cfg: StagingConfig, res: Any) -> bool:
            raise ReleaseIdentityConflict(
                f"Existing release state conflict for {cfg.release_id!r}: immutable candidate_sha"
            )

        receipt = create_ephemeral_staging(
            self.config,
            dry_run=False,
            now=self.now,
            creation_executor=conflicting_creator,
            cleanup_executor=lambda res: cleaned.append(str(res.get("id"))) or True,
        )

        self.assertFalse(receipt.success)
        self.assertEqual(cleaned, [])
        self.assertFalse(receipt.remediation_required)
        self.assertFalse(receipt.metadata.get("release_state_unverifiable", False))

    def test_orphan_tfstate_without_sidecars_fails_closed(self) -> None:
        """Regression: tfstate exists but no tfvars/inventory → unverifiable, not empty.

        Before the fix, validate_immutable_release_identity returned [] when
        only .tfstate existed (missing sidecars), which let
        make_terraform_creation_executor write new tfvars/inventory and apply
        against pre-existing state whose identity was unknown.
        """
        import tempfile

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            state_p, vars_p, inv_p = _terraform_state_paths(self.release_id, state_root)

            # Create ONLY the .tfstate file — no tfvars, no inventory
            state_p.write_text('{"version": 4, "resources": []}', encoding="utf-8")
            self.assertTrue(state_p.is_file())
            self.assertFalse(vars_p.is_file())
            self.assertFalse(inv_p.is_file())

            errors = validate_immutable_release_identity(self.config, state_root)

            # Must NOT be empty — that would allow overwriting unknown state
            self.assertTrue(errors, "Orphan tfstate with no sidecars must not validate as 'no existing release'")
            self.assertTrue(
                all(err.startswith(UNVERIFIABLE_STATE_PREFIX) for err in errors),
                f"All errors must be unverifiable-prefixed, got: {errors}",
            )
            self.assertTrue(any("neither tfvars nor inventory" in err for err in errors), errors)

    def test_orphan_tfstate_creation_executor_refuses_apply_and_no_sidecar_overwrite(self) -> None:
        """Regression: orphan .tfstate must block apply, preserve state, and never write sidecars.

        Proves three things:
        1. make_terraform_creation_executor raises ReleaseStateUnverifiable (no apply).
        2. create_ephemeral_staging does NOT run failure-path cleanup (no destroy of unknown resources).
        3. No new tfvars or inventory file is written (no sidecar overwrite of unknown identity).
        """
        import tempfile

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            state_p, vars_p, inv_p = _terraform_state_paths(self.release_id, state_root)

            # Pre-existing state file with no identity sidecars
            original_state_content = '{"version": 4, "serial": 1, "resources": [{"type": "google_sql_database"}]}'
            state_p.write_text(original_state_content, encoding="utf-8")

            # 1. Creation executor must raise ReleaseStateUnverifiable
            executor = make_terraform_creation_executor(
                module_dir=MODULE_DIR,
                state_dir=state_root,
                terraform_bin="/bin/true",
                initialize=False,
            )
            planned = plan_staging_resources(
                self.config,
                created_at=datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC),
                now=self.now,
            )
            with self.assertRaises(ReleaseStateUnverifiable) as ctx:
                executor(self.config, planned)
            self.assertIn("Existing release state conflict", str(ctx.exception))
            self.assertIn(UNVERIFIABLE_STATE_PREFIX, str(ctx.exception))

            # 2. No sidecar files were created or overwritten
            self.assertFalse(vars_p.is_file(), "tfvars must NOT be written for orphan state")
            self.assertFalse(inv_p.is_file(), "inventory must NOT be written for orphan state")

            # 3. Original state file is preserved untouched
            self.assertEqual(state_p.read_text(encoding="utf-8"), original_state_content)

            # 4. Full create_ephemeral_staging flow: no cleanup runs
            cleaned: list[str] = []
            receipt = create_ephemeral_staging(
                self.config,
                dry_run=False,
                now=self.now,
                creation_executor=make_terraform_creation_executor(
                    module_dir=MODULE_DIR,
                    state_dir=state_root,
                    terraform_bin="/bin/true",
                    initialize=False,
                ),
                cleanup_executor=lambda res: cleaned.append(str(res.get("id"))) or True,
            )
            self.assertFalse(receipt.success)
            self.assertEqual(cleaned, [], "Failure-path cleanup must NOT run against unverifiable state")
            self.assertTrue(receipt.metadata.get("existing_release_state_preserved"))
            self.assertTrue(receipt.metadata.get("release_state_unverifiable"))
            self.assertTrue(receipt.remediation_required)
            # State file still untouched after the full flow
            self.assertEqual(state_p.read_text(encoding="utf-8"), original_state_content)
            self.assertFalse(vars_p.is_file())
            self.assertFalse(inv_p.is_file())

    def test_cli_dry_run_rejects_unreadable_existing_state(self) -> None:
        import tempfile

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths, main

        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            _, vars_p, _ = _terraform_state_paths(self.release_id, state_root)
            vars_p.write_text("{ corrupt", encoding="utf-8")

            exit_code = main([
                "create",
                "--release-id", self.release_id,
                "--candidate-sha", "a" * 40,
                "--manifest-digest", "sha256:" + "b" * 64,
                "--project-id", "oday-staging-proj",
                "--api-image", self.config.api_image,
                "--web-image", self.config.web_image,
                "--worker-image", self.config.worker_image,
                "--scheduler-image", self.config.scheduler_image,
                "--owner-task-id", "ODP-EPHEMERAL-STAGING-IAC-001",
                "--release-profile", "full",
                "--state-dir", str(state_root),
                "--dry-run",
            ])
            self.assertEqual(exit_code, 1)


class ReleaseScopedAutoCleanupTests(unittest.TestCase):
    """Auto-cleanup must decide per release, because deletion is per release.

    ``make_terraform_deletion_executor`` runs one ``terraform destroy`` for the
    whole release state. Deciding expiry per inventory row therefore let a single
    expired resource take its still-active siblings, and the release state file,
    down with it.
    """

    def setUp(self) -> None:
        self.now = datetime(2026, 8, 25, 14, 0, 0, tzinfo=UTC)
        self.release_id = "odp-mixed-ttl-001"

    def _labels(self, *, created_at: datetime, ttl_hours: int) -> dict[str, str]:
        return generate_staging_labels(
            release_id=self.release_id,
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            created_at=created_at,
            ttl_hours=ttl_hours,
        )

    def _mixed_inventory(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "active-168h-res",
                "type": "google_sql_database",
                "raw_release_id": self.release_id,
                "labels": self._labels(created_at=self.now - timedelta(hours=1), ttl_hours=168),
            },
            {
                "id": "expired-24h-res",
                "type": "google_storage_bucket",
                "raw_release_id": self.release_id,
                "labels": self._labels(created_at=self.now - timedelta(hours=26), ttl_hours=24),
            },
        ]

    def test_expired_sibling_does_not_authorize_deleting_an_active_resource(self) -> None:
        deleted: list[str] = []

        # max_ttl_hours=168 keeps the active resource entirely off the orphan
        # list, so only the release grouping can protect it.
        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=self._mixed_inventory(),
            max_ttl_hours=168,
            now=self.now,
            auto_cleanup=True,
            deletion_executor=lambda res: deleted.append(str(res.get("id"))) or True,
        )

        self.assertEqual(deleted, [])
        self.assertEqual(result.active_count, 1)
        self.assertEqual(result.expired_count, 1)
        self.assertEqual(result.orphan_count, 1)
        self.assertEqual(result.cleaned_count, 0)
        self.assertEqual(result.failed_cleanups, 1)
        self.assertEqual(len(result.remediation_tasks), 1)
        self.assertTrue(
            any("not expired" in err for err in result.remediation_tasks[0]["errors"]),
            result.remediation_tasks[0],
        )

    def test_mixed_release_under_strict_policy_refuses_every_member(self) -> None:
        deleted: list[str] = []

        # max_ttl_hours=24 puts the over-policy active resource on the orphan
        # list too; it still must not be deleted, and neither may its sibling.
        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=self._mixed_inventory(),
            max_ttl_hours=24,
            now=self.now,
            auto_cleanup=True,
            deletion_executor=lambda res: deleted.append(str(res.get("id"))) or True,
        )

        self.assertEqual(deleted, [])
        self.assertEqual(result.orphan_count, 2)
        self.assertEqual(result.cleaned_count, 0)
        self.assertEqual(result.failed_cleanups, 2)
        self.assertEqual(len(result.remediation_tasks), 2)

    def test_label_only_sibling_blocks_the_whole_release(self) -> None:
        """A row whose raw id cannot be proven still shares the release state."""
        deleted: list[str] = []
        inventory = [
            {
                "id": "label-only-res",
                "type": "google_sql_database",
                "labels": self._labels(created_at=self.now - timedelta(hours=26), ttl_hours=24),
            },
            {
                "id": "expired-24h-res",
                "type": "google_storage_bucket",
                "raw_release_id": self.release_id,
                "labels": self._labels(created_at=self.now - timedelta(hours=26), ttl_hours=24),
            },
        ]

        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            now=self.now,
            auto_cleanup=True,
            deletion_executor=lambda res: deleted.append(str(res.get("id"))) or True,
        )

        self.assertEqual(deleted, [])
        self.assertEqual(result.cleaned_count, 0)
        self.assertEqual(result.failed_cleanups, 2)

    def test_terraform_destroy_and_release_state_survive_a_mixed_release(self) -> None:
        """End-to-end proof against the real release-scoped deletion executor."""
        import tempfile

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            state_p, vars_p, inv_p = _terraform_state_paths(self.release_id, state_root)
            state_p.write_text('{"live": "terraform state"}', encoding="utf-8")
            vars_p.write_text(json.dumps({"release_id": self.release_id}), encoding="utf-8")
            inv_p.write_text("[]", encoding="utf-8")

            # /bin/true makes every terraform call "succeed", so a destroy that
            # runs would unlink all three release files.
            result = scan_orphans(
                project_id="oday-staging-proj",
                resource_inventory=self._mixed_inventory(),
                max_ttl_hours=168,
                now=self.now,
                auto_cleanup=True,
                deletion_executor=make_terraform_deletion_executor(
                    self.release_id,
                    module_dir=MODULE_DIR,
                    state_dir=state_root,
                    terraform_bin="/bin/true",
                    initialize=False,
                ),
            )

            self.assertEqual(result.cleaned_count, 0)
            self.assertEqual(result.failed_cleanups, 1)
            self.assertTrue(state_p.is_file(), "release-scoped destroy removed live state")
            self.assertTrue(vars_p.is_file())
            self.assertTrue(inv_p.is_file())

    def test_fully_expired_release_is_still_cleaned_as_one_unit(self) -> None:
        """The grouping gate must not block a release that really is finished."""
        import tempfile
        import unittest.mock as mock

        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        inventory = [
            {
                "id": "expired-db",
                "type": "google_sql_database",
                "raw_release_id": self.release_id,
                "labels": self._labels(created_at=self.now - timedelta(hours=30), ttl_hours=24),
            },
            {
                "id": "expired-bucket",
                "type": "google_storage_bucket",
                "raw_release_id": self.release_id,
                "labels": self._labels(created_at=self.now - timedelta(hours=26), ttl_hours=24),
            },
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            state_p, vars_p, inv_p = _terraform_state_paths(self.release_id, state_root)
            state_p.write_text('{"live": "terraform state"}', encoding="utf-8")
            vars_p.write_text(
                json.dumps(
                    {"release_id": self.release_id, "project_id": "oday-staging-proj", "region": "asia-east1"}
                ),
                encoding="utf-8",
            )
            inv_p.write_text("[]", encoding="utf-8")

            # No staging load balancer backend service is listed, so there is
            # no release Web NEG to detach before the destroy.
            with mock.patch(
                "product_ops.deployment.staging_lifecycle._live_gcloud", return_value="[]"
            ) as cloud:
                result = scan_orphans(
                    project_id="oday-staging-proj",
                    resource_inventory=inventory,
                    now=self.now,
                    auto_cleanup=True,
                    deletion_executor=make_terraform_deletion_executor(
                        self.release_id,
                        module_dir=MODULE_DIR,
                        state_dir=state_root,
                        terraform_bin="/bin/true",
                        initialize=False,
                    ),
                )
            self.assertEqual(cloud.call_args.args[0][:3], ["compute", "backend-services", "list"])

            self.assertEqual(result.cleaned_count, 2)
            self.assertEqual(result.failed_cleanups, 0)
            self.assertEqual(result.remediation_tasks, [])
            self.assertFalse(state_p.exists())
            self.assertFalse(vars_p.exists())
            self.assertFalse(inv_p.exists())

    def test_separate_releases_do_not_block_each_other(self) -> None:
        deleted: list[str] = []
        other_release = "odp-other-release-001"
        inventory = [
            {
                "id": "active-other",
                "type": "google_sql_database",
                "raw_release_id": other_release,
                "labels": generate_staging_labels(
                    release_id=other_release,
                    candidate_sha="c" * 40,
                    manifest_digest="sha256:" + "d" * 64,
                    owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
                    created_at=self.now - timedelta(hours=1),
                    ttl_hours=24,
                ),
            },
            {
                "id": "expired-mine",
                "type": "google_storage_bucket",
                "raw_release_id": self.release_id,
                "labels": self._labels(created_at=self.now - timedelta(hours=26), ttl_hours=24),
            },
        ]

        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            now=self.now,
            auto_cleanup=True,
            deletion_executor=lambda res: deleted.append(str(res.get("id"))) or True,
        )

        self.assertEqual(deleted, ["expired-mine"])
        self.assertEqual(result.cleaned_count, 1)
        self.assertEqual(result.failed_cleanups, 0)


class FailClosedReviewBlockerRegressionTests(unittest.TestCase):
    """Regression tests for the three fail-closed review blockers.

    These directly correspond to the Codex2 REOPEN findings:
    (1) validate_immutable_release_identity must fail closed when tfstate+inventory
        but no tfvars, and must check ALL inventory rows for project/tenant/created_at.
    (2) cleanup_ephemeral_staging must refuse when same-release siblings have
        invalid or incomplete labels, and must refuse when labels are non-mapping.
    (3) scan_orphans must report non-mapping labels as orphans, never skip silently.
    """

    def setUp(self) -> None:
        import tempfile
        self.state_dir = Path(tempfile.mkdtemp(prefix="review-blockers-"))
        self.config = StagingConfig(
            release_id="odp-blocker-regression-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            project_id="oday-staging-proj",
            kms_key_id="projects/oday-staging-proj/locations/asia-east1/keyRings/staging/cryptoKeys/release",
            deployer_service_account_email="deployer@oday-staging-proj.iam.gserviceaccount.com",
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            created_at="2026-08-24T10:00:00Z",
        )
        self.now = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.state_dir, ignore_errors=True)

    # --- Blocker 1: validate_immutable_release_identity ---

    def test_tfstate_plus_inventory_no_tfvars_fails_closed(self) -> None:
        """Regression: tfstate + inventory without tfvars is unverifiable."""
        from product_ops.deployment.staging_lifecycle import (
            _terraform_state_paths,
        )
        state_path, _tfvars, inventory_path = _terraform_state_paths(
            self.config.release_id, self.state_dir,
        )
        state_path.write_text("{}", encoding="utf-8")
        labels = generate_staging_labels(
            release_id=self.config.release_id,
            candidate_sha=self.config.candidate_sha,
            manifest_digest=self.config.manifest_digest,
            owner_task_id=self.config.owner_task_id,
            created_at=self.now,
        )
        inventory_path.write_text(json.dumps([{
            "type": "google_sql_database",
            "name": "db",
            "id": "db-id",
            "labels": labels,
        }]), encoding="utf-8")

        errors = validate_immutable_release_identity(self.config, self.state_dir)
        self.assertTrue(len(errors) > 0, "Expected unverifiable error, got empty")
        self.assertTrue(
            any(UNVERIFIABLE_STATE_PREFIX in e for e in errors),
            f"Expected UNVERIFIABLE_STATE_PREFIX in errors, got: {errors}",
        )
        self.assertTrue(
            any("without the authoritative tfvars sidecar" in e for e in errors),
            f"Expected 'without the authoritative tfvars sidecar' in errors, got: {errors}",
        )

    def test_inventory_all_rows_checked_not_just_first(self) -> None:
        """Regression: a conflicting 2nd-row candidate_sha must be caught."""
        from product_ops.deployment.staging_lifecycle import (
            _terraform_state_paths,
        )
        _state, tfvars_path, inventory_path = _terraform_state_paths(
            self.config.release_id, self.state_dir,
        )
        tfvars_path.write_text(json.dumps({
            "release_id": self.config.release_id,
            "candidate_sha": self.config.candidate_sha,
            "manifest_digest": self.config.manifest_digest,
            "project_id": self.config.project_id,
            "tenant_id": resolve_tenant_id(self.config.release_id, ""),
            "created_at": self.config.created_at,
        }), encoding="utf-8")

        good_labels = generate_staging_labels(
            release_id=self.config.release_id,
            candidate_sha=self.config.candidate_sha,
            manifest_digest=self.config.manifest_digest,
            owner_task_id=self.config.owner_task_id,
            created_at=self.now,
        )
        bad_labels = dict(good_labels)
        bad_labels["candidate_sha"] = "f" * 40

        inventory_path.write_text(json.dumps([
            {"type": "bucket", "name": "row0", "id": "id0", "labels": good_labels},
            {"type": "db", "name": "row1", "id": "id1", "labels": bad_labels},
        ]), encoding="utf-8")

        errors = validate_immutable_release_identity(self.config, self.state_dir)
        self.assertTrue(len(errors) > 0, "Expected error for mismatched row 1")
        self.assertTrue(
            any("at index 1" in e for e in errors),
            f"Expected index 1 reference in errors, got: {errors}",
        )

    def test_inventory_non_dict_row_fails_closed(self) -> None:
        """Regression: a non-dict inventory row is unverifiable."""
        from product_ops.deployment.staging_lifecycle import (
            _terraform_state_paths,
        )
        _state, tfvars_path, inventory_path = _terraform_state_paths(
            self.config.release_id, self.state_dir,
        )
        tfvars_path.write_text(json.dumps({
            "release_id": self.config.release_id,
            "candidate_sha": self.config.candidate_sha,
            "manifest_digest": self.config.manifest_digest,
        }), encoding="utf-8")
        inventory_path.write_text(json.dumps([
            "not-a-dict-row",
        ]), encoding="utf-8")

        errors = validate_immutable_release_identity(self.config, self.state_dir)
        self.assertTrue(len(errors) > 0)
        self.assertTrue(
            any("non-dict entry at index 0" in e for e in errors),
            f"Expected non-dict error, got: {errors}",
        )

    def test_inventory_tenant_mismatch_caught(self) -> None:
        """Regression: mismatched tenant label across inventory must be caught."""
        from product_ops.deployment.staging_lifecycle import (
            _terraform_state_paths,
            bounded_label_value,
        )
        _state, tfvars_path, inventory_path = _terraform_state_paths(
            self.config.release_id, self.state_dir,
        )
        tfvars_path.write_text(json.dumps({
            "release_id": self.config.release_id,
            "candidate_sha": self.config.candidate_sha,
            "manifest_digest": self.config.manifest_digest,
            "project_id": self.config.project_id,
            "tenant_id": resolve_tenant_id(self.config.release_id, ""),
            "created_at": self.config.created_at,
        }), encoding="utf-8")

        labels = generate_staging_labels(
            release_id=self.config.release_id,
            candidate_sha=self.config.candidate_sha,
            manifest_digest=self.config.manifest_digest,
            owner_task_id=self.config.owner_task_id,
            created_at=self.now,
        )
        tampered_labels = dict(labels)
        tampered_labels["tenant"] = bounded_label_value("wrong-tenant-id")

        inventory_path.write_text(json.dumps([
            {"type": "bucket", "name": "row0", "id": "id0", "labels": tampered_labels},
        ]), encoding="utf-8")

        errors = validate_immutable_release_identity(self.config, self.state_dir)
        self.assertTrue(
            any("immutable tenant label" in e for e in errors),
            f"Expected tenant label mismatch error, got: {errors}",
        )

    def test_inventory_created_at_mismatch_caught(self) -> None:
        """Regression: mismatched created_at across inventory must be caught."""
        from product_ops.deployment.staging_lifecycle import (
            _terraform_state_paths,
        )
        _state, tfvars_path, inventory_path = _terraform_state_paths(
            self.config.release_id, self.state_dir,
        )
        tfvars_path.write_text(json.dumps({
            "release_id": self.config.release_id,
            "candidate_sha": self.config.candidate_sha,
            "manifest_digest": self.config.manifest_digest,
            "project_id": self.config.project_id,
            "tenant_id": resolve_tenant_id(self.config.release_id, ""),
            "created_at": self.config.created_at,
        }), encoding="utf-8")

        labels = generate_staging_labels(
            release_id=self.config.release_id,
            candidate_sha=self.config.candidate_sha,
            manifest_digest=self.config.manifest_digest,
            owner_task_id=self.config.owner_task_id,
            created_at=self.now,
        )
        tampered_labels = dict(labels)
        tampered_labels["created_at"] = "2099-01-01-00-00-00"

        config_with_time = StagingConfig(
            release_id=self.config.release_id,
            candidate_sha=self.config.candidate_sha,
            manifest_digest=self.config.manifest_digest,
            project_id=self.config.project_id,
            owner_task_id=self.config.owner_task_id,
            created_at="2026-08-24T12:00:00Z",
        )
        inventory_path.write_text(json.dumps([
            {"type": "bucket", "name": "row0", "id": "id0", "labels": tampered_labels},
        ]), encoding="utf-8")

        errors = validate_immutable_release_identity(config_with_time, self.state_dir)
        self.assertTrue(
            any("authoritative created_at" in e for e in errors),
            f"Expected created_at mismatch error, got: {errors}",
        )

    # --- Blocker 2: cleanup_ephemeral_staging ---

    def test_cleanup_refuses_same_release_sibling_invalid_labels(self) -> None:
        """Regression: cleanup refuses when any sibling has incomplete labels."""
        labels_good = generate_staging_labels(
            release_id="odp-sibling-test-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )
        labels_bad = dict(labels_good)
        labels_bad["candidate_sha"] = ""

        inventory = [
            {"id": "good-res", "type": "bucket", "labels": labels_good},
            {"id": "bad-res", "type": "db", "labels": labels_bad},
        ]
        receipt = cleanup_ephemeral_staging(
            release_id="odp-sibling-test-001",
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            dry_run=True,
        )
        self.assertFalse(receipt.success)
        self.assertTrue(receipt.remediation_required)
        self.assertTrue(
            any("incomplete or invalid ownership labels" in e for e in receipt.errors),
            f"Expected sibling validation error, got: {receipt.errors}",
        )

    def test_cleanup_refuses_non_mapping_labels_in_inventory(self) -> None:
        """Regression: cleanup refuses when inventory has non-mapping labels."""
        labels_good = generate_staging_labels(
            release_id="odp-nonmap-test-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )
        inventory = [
            {"id": "good-res", "type": "bucket", "labels": labels_good},
            {"id": "bad-res", "type": "db", "labels": "not-a-mapping"},
        ]
        receipt = cleanup_ephemeral_staging(
            release_id="odp-nonmap-test-001",
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            dry_run=True,
        )
        self.assertFalse(receipt.success)
        self.assertTrue(receipt.remediation_required)
        self.assertTrue(
            any("unreadable labels" in e for e in receipt.errors),
            f"Expected non-mapping label error, got: {receipt.errors}",
        )

    def test_cleanup_succeeds_when_all_siblings_valid(self) -> None:
        """Positive: cleanup succeeds when all same-release resources are valid."""
        labels = generate_staging_labels(
            release_id="odp-allgood-test-001",
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
        )
        inventory = [
            {"id": "res1", "type": "bucket", "labels": labels},
            {"id": "res2", "type": "db", "labels": labels},
        ]
        receipt = cleanup_ephemeral_staging(
            release_id="odp-allgood-test-001",
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            dry_run=True,
        )
        self.assertTrue(receipt.success)
        self.assertEqual(len(receipt.resources), 2)

    # --- Blocker 3: scan_orphans ---

    def test_scan_orphans_reports_non_mapping_labels_as_orphan(self) -> None:
        """Regression: non-mapping labels must be reported, not silently skipped."""
        inventory = [
            {"id": "malformed-res", "type": "bucket", "labels": "not-a-dict"},
            {"id": "also-malformed", "type": "db", "labels": 42},
            {"id": "list-labels", "type": "svc", "labels": ["a", "b"]},
        ]
        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            now=self.now,
        )
        self.assertEqual(result.orphan_count, 3, f"Expected 3 orphans, got {result.orphan_count}")
        for orphan in result.orphan_resources:
            self.assertIn("non-mapping labels", orphan["reason"])
        self.assertEqual(len(result.alerts), 3)
        for alert in result.alerts:
            self.assertIn("non-mapping labels", alert)

    def test_scan_orphans_non_mapping_labels_not_auto_deleted(self) -> None:
        """Regression: non-mapping labels resources must not be auto-deleted."""
        deleted: list[str] = []
        inventory = [
            {"id": "malformed-res", "type": "bucket", "labels": "not-a-dict"},
        ]
        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            now=self.now,
            auto_cleanup=True,
            deletion_executor=lambda res: deleted.append(str(res.get("id"))) or True,
        )
        self.assertEqual(len(deleted), 0, "Non-mapping labels resources must not be auto-deleted")
        self.assertEqual(result.orphan_count, 1)
        self.assertEqual(result.cleaned_count, 0)

    def test_scan_orphans_non_mapping_counted_in_total(self) -> None:
        """Regression: non-mapping labels resources must count in total_scanned."""
        inventory = [
            {"id": "normal", "type": "bucket", "labels": {}},
            {"id": "malformed", "type": "db", "labels": None},
        ]
        result = scan_orphans(
            project_id="oday-staging-proj",
            resource_inventory=inventory,
            now=self.now,
        )
        self.assertEqual(result.total_scanned, 2)
        self.assertEqual(result.orphan_count, 1)


class IncompleteReleaseIdentityBundleTests(unittest.TestCase):
    """A partial authoritative bundle must never read as "no existing release".

    Every immutable comparison in ``validate_immutable_release_identity`` is a
    no-op when the stored side is absent, so a truncated tfvars sidecar (in the
    limit, ``{}``) used to return ``[]``. The creation executor then overwrote
    the sidecars and applied against a ``.tfstate`` whose candidate, manifest,
    images, project, tenant, and created_at nobody could prove.
    """

    def setUp(self) -> None:
        import tempfile

        self.state_dir = Path(tempfile.mkdtemp(prefix="incomplete-identity-"))
        self.release_id = "odp-incomplete-bundle-001"
        self.config = StagingConfig(
            release_id=self.release_id,
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            project_id="oday-staging-proj",
            kms_key_id="projects/oday-staging-proj/locations/asia-east1/keyRings/staging/cryptoKeys/release",
            deployer_service_account_email="deployer@oday-staging-proj.iam.gserviceaccount.com",
            region="asia-east1",
            api_image="asia-east1-docker.pkg.dev/proj/repo/api@sha256:" + "c" * 64,
            web_image="asia-east1-docker.pkg.dev/proj/repo/web@sha256:" + "d" * 64,
            worker_image="asia-east1-docker.pkg.dev/proj/repo/worker@sha256:" + "e" * 64,
            scheduler_image="asia-east1-docker.pkg.dev/proj/repo/scheduler@sha256:" + "f" * 64,
            owner_task_id="ODP-EPHEMERAL-STAGING-IAC-001",
            created_at="2026-08-24T12:00:00Z",
        )
        self.created_dt = datetime(2026, 8, 24, 12, 0, 0, tzinfo=UTC)
        self.now = datetime(2026, 8, 24, 13, 0, 0, tzinfo=UTC)

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.state_dir, ignore_errors=True)

    def _paths(self) -> tuple[Path, Path, Path]:
        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        return _terraform_state_paths(self.release_id, self.state_dir)

    def _inventory_rows(self) -> list[dict[str, Any]]:
        labels = generate_staging_labels(
            release_id=self.release_id,
            candidate_sha=self.config.candidate_sha,
            manifest_digest=self.config.manifest_digest,
            owner_task_id=self.config.owner_task_id,
            created_at=self.created_dt,
        )
        return [
            {
                "type": "google_storage_bucket",
                "name": "bucket",
                "id": "bucket-id",
                "release_id": self.release_id,
                "raw_release_id": self.release_id,
                "labels": labels,
            }
        ]

    def _seed(self, tfvars: Any, *, inventory: bool = True) -> None:
        state_path, tfvars_path, inventory_path = self._paths()
        state_path.write_text("{}", encoding="utf-8")
        tfvars_path.write_text(json.dumps(tfvars), encoding="utf-8")
        if inventory:
            inventory_path.write_text(json.dumps(self._inventory_rows()), encoding="utf-8")

    def test_empty_tfvars_object_is_unverifiable(self) -> None:
        """tfstate plus a parseable but empty tfvars proves nothing."""
        self._seed({})

        errors = validate_immutable_release_identity(self.config, self.state_dir)

        self.assertTrue(errors, "tfvars={} must not validate as 'no existing release'")
        self.assertTrue(
            any(err.startswith(UNVERIFIABLE_STATE_PREFIX) for err in errors), errors
        )
        self.assertTrue(
            any("missing the immutable identity field" in err for err in errors), errors
        )

    def test_tfvars_missing_any_single_identity_field_is_unverifiable(self) -> None:
        """Dropping one field at a time must always fail closed on that field."""
        from product_ops.deployment.staging_lifecycle import (
            IMMUTABLE_RELEASE_IDENTITY_FIELDS,
        )

        complete = generate_tfvars(self.config)
        self.assertEqual(validate_immutable_release_identity(self.config, self.state_dir), [])

        for field in IMMUTABLE_RELEASE_IDENTITY_FIELDS:
            with self.subTest(field=field):
                partial = dict(complete)
                partial.pop(field)
                self._seed(partial)

                errors = validate_immutable_release_identity(self.config, self.state_dir)

                self.assertTrue(errors, f"missing {field} must fail closed")
                self.assertTrue(
                    any(
                        err.startswith(UNVERIFIABLE_STATE_PREFIX)
                        and field in err
                        for err in errors
                    ),
                    f"{field}: {errors}",
                )

    def test_reviewer_probe_bundle_is_unverifiable(self) -> None:
        """The exact probe from the review: identity minus images and created_at."""
        self._seed(
            {
                "release_id": self.release_id,
                "candidate_sha": self.config.candidate_sha,
                "manifest_digest": self.config.manifest_digest,
                "project_id": self.config.project_id,
                "tenant_id": resolve_tenant_id(self.release_id, ""),
            }
        )

        errors = validate_immutable_release_identity(self.config, self.state_dir)

        self.assertTrue(errors)
        joined = " ".join(errors)
        for field in ("region", "api_image", "web_image", "created_at", "owner_task_id"):
            self.assertIn(field, joined)

    def test_stored_release_id_must_match_this_release(self) -> None:
        """A sidecar recorded for another release may not be applied against."""
        foreign = dict(generate_tfvars(self.config))
        foreign["release_id"] = "odp-some-other-release-999"
        self._seed(foreign)

        errors = validate_immutable_release_identity(self.config, self.state_dir)

        self.assertTrue(
            any("was provisioned for a different release_id" in err for err in errors),
            errors,
        )

    def test_region_and_owner_task_are_immutable(self) -> None:
        self._seed(generate_tfvars(self.config))

        moved = dataclasses_replace(self.config, region="us-central1")
        self.assertTrue(
            any("immutable region" in err for err in validate_immutable_release_identity(moved, self.state_dir)),
        )

        reassigned = dataclasses_replace(self.config, owner_task_id="ODP-SOME-OTHER-TASK-001")
        self.assertTrue(
            any(
                "immutable owner_task_id" in err
                for err in validate_immutable_release_identity(reassigned, self.state_dir)
            ),
        )

    def test_tfstate_and_tfvars_without_inventory_is_unverifiable(self) -> None:
        """Without the ownership manifest the resource set cannot be enumerated."""
        self._seed(generate_tfvars(self.config), inventory=False)

        errors = validate_immutable_release_identity(self.config, self.state_dir)

        self.assertTrue(errors)
        self.assertTrue(
            any(err.startswith(UNVERIFIABLE_STATE_PREFIX) for err in errors), errors
        )
        self.assertTrue(
            any("without the release-scoped inventory manifest" in err for err in errors),
            errors,
        )

    def test_inventory_row_without_full_ownership_labels_is_unverifiable(self) -> None:
        """A row that cannot prove ownership makes the manifest unusable."""
        rows = self._inventory_rows()
        rows[0]["labels"].pop("owner_task")
        state_path, tfvars_path, inventory_path = self._paths()
        state_path.write_text("{}", encoding="utf-8")
        tfvars_path.write_text(json.dumps(generate_tfvars(self.config)), encoding="utf-8")
        inventory_path.write_text(json.dumps(rows), encoding="utf-8")

        errors = validate_immutable_release_identity(self.config, self.state_dir)

        self.assertTrue(
            any("do not prove" in err and "full release-scoped ownership" in err for err in errors),
            errors,
        )

    def test_complete_matching_bundle_still_validates_clean(self) -> None:
        """The guard must not block a legitimate idempotent rerun."""
        self._seed(generate_tfvars(self.config))

        self.assertEqual(validate_immutable_release_identity(self.config, self.state_dir), [])

        # A rerun that omits created_at adopts the stored authoritative value.
        without_created = dataclasses_replace(self.config, created_at="")
        self.assertEqual(
            validate_immutable_release_identity(without_created, self.state_dir), []
        )

    def test_creation_executor_refuses_partial_bundle_without_write_or_apply(self) -> None:
        """No sidecar overwrite, no terraform apply against unverifiable state."""
        import unittest.mock as mock

        partial = {
            "release_id": self.release_id,
            "candidate_sha": self.config.candidate_sha,
            "manifest_digest": self.config.manifest_digest,
            "project_id": self.config.project_id,
            "tenant_id": resolve_tenant_id(self.release_id, ""),
        }
        self._seed(partial)
        state_path, tfvars_path, inventory_path = self._paths()
        inventory_before = inventory_path.read_text(encoding="utf-8")

        executor = make_terraform_creation_executor(
            module_dir=MODULE_DIR,
            state_dir=self.state_dir,
            initialize=False,
        )
        planned = plan_staging_resources(self.config, created_at=self.created_dt, now=self.now)

        with mock.patch("product_ops.deployment.staging_lifecycle._run_terraform") as run_tf:
            with self.assertRaises(ReleaseStateUnverifiable) as ctx:
                executor(self.config, planned)

        self.assertIn(UNVERIFIABLE_STATE_PREFIX, str(ctx.exception))
        run_tf.assert_not_called()
        # The operator's evidence must survive untouched.
        self.assertEqual(json.loads(tfvars_path.read_text(encoding="utf-8")), partial)
        self.assertEqual(inventory_path.read_text(encoding="utf-8"), inventory_before)
        self.assertEqual(state_path.read_text(encoding="utf-8"), "{}")

    def test_create_never_cleans_up_after_a_partial_bundle_refusal(self) -> None:
        """Failure-path cleanup would destroy exactly what the guard protected."""
        self._seed({})
        deleted: list[str] = []

        executor = make_terraform_creation_executor(
            module_dir=MODULE_DIR,
            state_dir=self.state_dir,
            initialize=False,
        )
        receipt = create_ephemeral_staging(
            self.config,
            dry_run=False,
            now=self.now,
            creation_executor=executor,
            cleanup_executor=lambda res: deleted.append(str(res.get("id"))) or True,
        )

        self.assertFalse(receipt.success)
        self.assertEqual(deleted, [], "unverifiable state must never trigger cleanup")
        self.assertTrue(receipt.metadata.get("existing_release_state_preserved"))
        self.assertTrue(receipt.metadata.get("release_state_unverifiable"))
        self.assertNotIn("failure_cleanup_receipt", receipt.metadata)
        self.assertTrue(receipt.remediation_required)
        self.assertTrue(any(UNVERIFIABLE_STATE_PREFIX in err for err in receipt.errors), receipt.errors)


class EphemeralStagingVerificationAndHoldTests(unittest.TestCase):
    def setUp(self) -> None:
        self.release_id = "odp-20260824-001"
        self.candidate_sha = "a" * 40
        self.manifest_digest = "sha256:" + "b" * 64
        self.project_id = "oday-staging-proj"
        self.now = datetime(2026, 8, 27, 6, 0, 0, tzinfo=UTC)

    def test_admitted_manifest_binds_the_snapshot_reference_without_claiming_materialization(self) -> None:
        from delivery_toolchain.release.release_manifest import compute_manifest_digest
        from product_ops.deployment.staging_lifecycle import verify_ephemeral_staging
        from tests.release.test_runtime_admission import build_manifest

        manifest = build_manifest(self.candidate_sha)
        manifest["release_id"] = self.release_id
        manifest["manifest_digest"] = compute_manifest_digest(manifest)
        snapshot = manifest["data_snapshot"]
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "RELEASE_MANIFEST.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            receipt = verify_ephemeral_staging(
                self.release_id, self.candidate_sha, manifest["manifest_digest"], self.project_id,
                dry_run=True, stage_executor=lambda _stage, _context: {"success": True},
                release_profile="full", admitted_manifest_path=path,
            )
            self.assertTrue(receipt.success, receipt.errors)
            stage = next(row for row in receipt.resources if row["stage"] == "data_platform_snapshot")
            self.assertTrue(stage["details"].startswith("Dry-run snapshot stage."))
            self.assertEqual(stage["proof"]["data_snapshot"], {
                "manifest_digest": manifest["manifest_digest"],
                "snapshot_id": snapshot["id"],
                "object_generation": snapshot["object_generation"],
                "content_sha256": snapshot["content_sha256"],
                "data_contract_digest": snapshot["data_contract_digest"],
                "materialization_verified": False,
            })
            self.assertNotIn(snapshot["uri"], json.dumps(receipt.to_dict()))

            for release_id, sha, digest, profile in (
                ("odp-other-release", self.candidate_sha, manifest["manifest_digest"], "full"),
                (self.release_id, "c" * 40, manifest["manifest_digest"], "full"),
                (self.release_id, self.candidate_sha, self.manifest_digest, "full"),
                (self.release_id, self.candidate_sha, manifest["manifest_digest"], "core-ops"),
            ):
                with self.subTest(release_id=release_id, sha=sha, digest=digest, profile=profile):
                    def unexpected_stage(*_args):
                        self.fail("a mismatched admitted manifest must stop rehearsal stages")

                    rejected = verify_ephemeral_staging(
                        release_id, sha, digest, self.project_id,
                        dry_run=True, stage_executor=unexpected_stage,
                        release_profile=profile, admitted_manifest_path=path,
                    )
                    self.assertFalse(rejected.success)
                    self.assertEqual(rejected.resources, [])

    def test_full_live_verification_stops_before_domain_switch_on_health_only_snapshot(self) -> None:
        from unittest.mock import patch

        from delivery_toolchain.release.release_manifest import compute_manifest_digest
        from product_ops.deployment import staging_lifecycle as lifecycle
        from tests.release.test_runtime_admission import build_manifest

        manifest = build_manifest(self.candidate_sha)
        manifest["release_id"] = self.release_id
        manifest["manifest_digest"] = compute_manifest_digest(manifest)
        self.manifest_digest = manifest["manifest_digest"]
        outputs = self._valid_outputs()
        outputs["staging_audit_worm"] = lifecycle._staging_audit_runtime_env(self.release_id, self.project_id)
        operator = outputs["staging_runtime_service_account"]
        stages = []

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "RELEASE_MANIFEST.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            with (
                patch.object(
                    lifecycle, "_load_live_state_for_release", return_value=({"outputs": outputs}, None, []),
                ),
                patch.object(lifecycle, "_live_gcloud", side_effect=lambda argv, **_kwargs: argv[3]),
                patch.object(lifecycle, "_live_identity_token", return_value="fake-token"),
                patch.object(lifecycle, "_live_json_get", return_value={"status": "ok"}) as health,
            ):
                live_executor = lifecycle.make_live_rehearsal_executor(
                    outputs, project_id=self.project_id, region="asia-east1", operator_identity=operator,
                )

                def execute(stage, context):
                    stages.append(stage)
                    if stage == "data_platform_snapshot":
                        return live_executor(stage, context)
                    return {"success": True}

                receipt = lifecycle.verify_ephemeral_staging(
                    self.release_id, self.candidate_sha, self.manifest_digest, self.project_id,
                    operator_identity=operator, lifecycle_outputs=outputs, stage_executor=execute,
                    worker_image=outputs["staging_worker_image"], scheduler_image=outputs["staging_scheduler_image"],
                    release_profile="full", admitted_manifest_path=path, now=self.now,
                )
                health.assert_called_once_with(f"{outputs['staging_api_uri']}/platform/health", "fake-token")

        self.assertFalse(receipt.success)
        self.assertTrue(receipt.remediation_required)
        self.assertEqual(stages, ["db_expand_migration", "data_platform_snapshot"])
        snapshot_receipt = receipt.resources[-1]
        self.assertEqual(snapshot_receipt["status"], "failed")
        self.assertFalse(snapshot_receipt["proof"]["data_snapshot"]["materialization_verified"])
        self.assertIn("materialization", snapshot_receipt["details"])

    def test_full_snapshot_stage_runs_readback_against_the_same_imported_release(self) -> None:
        from unittest.mock import patch

        from delivery_toolchain.release.release_manifest import compute_manifest_digest
        from product_ops.deployment import staging_lifecycle as lifecycle
        from product_ops.deployment.staging_snapshot import STAGING_SNAPSHOT_FORECAST_TABLES
        from tests.release.test_runtime_admission import build_manifest

        manifest = build_manifest(self.candidate_sha)
        manifest["release_id"] = self.release_id
        manifest["data_snapshot"]["uri"] = "gs://snapshots-taiwan/release.sql"
        manifest["manifest_digest"] = compute_manifest_digest(manifest)
        self.manifest_digest = manifest["manifest_digest"]
        snapshot = manifest["data_snapshot"]
        outputs = self._valid_outputs()
        audit = lifecycle._staging_audit_runtime_env(self.release_id, self.project_id)
        outputs["staging_audit_worm"] = audit
        base_counts = {"core.tenants": 1, "core.stores": 10, "odp_runtime.durable_documents": 1}
        checkpoint = {
            "status": "imported", "hold_released": True, "operation": "op-import-1",
            "release_id": self.release_id, "manifest_digest": self.manifest_digest,
            "candidate_sha": self.candidate_sha, "snapshot_id": snapshot["id"], "source_uri": snapshot["uri"],
            "object_generation": snapshot["object_generation"], "content_sha256": snapshot["content_sha256"],
            "data_contract_digest": snapshot["data_contract_digest"], "destination_generation": 23,
            "copy_counts": {**base_counts, **dict.fromkeys(STAGING_SNAPSHOT_FORECAST_TABLES, 1)},
            "target": outputs,
        }
        marker = {"outputs": outputs, "snapshot_import": checkpoint}
        operator = outputs["staging_runtime_service_account"]
        job_description = {
            "template": {"template": {
                "containers": [{
                    "image": outputs["staging_worker_image"],
                    "env": [{"name": name, "value": value} for name, value in audit.items()],
                }],
                "vpcAccess": {"egress": "ALL_TRAFFIC"},
            }},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "RELEASE_MANIFEST.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            for actual_identity in (operator, "wrong-runtime@invalid.example"):
                with self.subTest(actual_identity=actual_identity):
                    job_description["template"]["template"]["serviceAccount"] = actual_identity
                    with (
                        patch.object(lifecycle, "_load_live_state_for_release", return_value=(marker, [], [])),
                        patch.object(lifecycle, "_live_gcloud", side_effect=lambda argv, **_kw: argv[3]) as cloud,
                        patch.object(lifecycle, "_live_cloud_run_description", return_value=job_description),
                        patch.object(lifecycle, "_live_identity_token", return_value="fake-token"),
                        patch.object(lifecycle, "_live_json_get", return_value={"status": "ok"}),
                    ):
                        executor = lifecycle.make_live_rehearsal_executor(
                            outputs, project_id=self.project_id, region="asia-east1", operator_identity=operator,
                        )
                        stages = []

                        def execute(stage, context, called_stages=stages, live_executor=executor):
                            called_stages.append(stage)
                            if stage == "data_platform_snapshot":
                                return live_executor(stage, context)
                            return {"success": stage != "api_web_authenticated_smoke"}

                        receipt = lifecycle.verify_ephemeral_staging(
                            self.release_id, self.candidate_sha, self.manifest_digest, self.project_id,
                            operator_identity=operator, lifecycle_outputs=outputs, stage_executor=execute,
                            worker_image=outputs["staging_worker_image"], scheduler_image=outputs["staging_scheduler_image"],
                            release_profile="full", admitted_manifest_path=path, now=self.now, state_dir=directory,
                        )
                    self.assertFalse(receipt.success)
                    self.assertNotIn("web_custom_domain", stages)
                    snapshot_stage = next(stage for stage in receipt.resources if stage["stage"] == "data_platform_snapshot")
                    proof = snapshot_stage["proof"]["data_snapshot"]
                    job_calls = [
                        call.args[0] for call in cloud.call_args_list if call.args[0][:3] == ["run", "jobs", "execute"]
                    ]
                    if actual_identity == operator:
                        self.assertTrue(proof["materialization_verified"])
                        self.assertEqual(proof["sql_import_operation"], "op-import-1")
                        self.assertEqual(len(job_calls), 1)
                        args = next(arg for arg in job_calls[0] if arg.startswith("--args=")).split(",")
                        self.assertIn(f"--runtime-service-account={operator}", args)
                        self.assertIn("api_web_authenticated_smoke", stages)
                    else:
                        self.assertFalse(proof["materialization_verified"])
                        self.assertEqual(job_calls, [])
                        self.assertNotIn("api_web_authenticated_smoke", stages)
                        self.assertIn("raised exception: RuntimeError", snapshot_stage["details"])

    def test_full_live_verification_requires_the_same_admitted_manifest_before_stages(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        outputs = self._valid_outputs()
        with (
            patch.object(lifecycle, "_load_live_state_for_release", return_value=({"outputs": outputs}, None, [])),
            patch.object(lifecycle, "_write_lifecycle_state") as write_marker,
        ):
            stages = []

            def record_stage(stage, _context):
                stages.append(stage)
                return {"success": True}

            receipt = lifecycle.verify_ephemeral_staging(
                self.release_id, self.candidate_sha, self.manifest_digest, self.project_id,
                operator_identity=outputs["staging_runtime_service_account"], lifecycle_outputs=outputs,
                worker_image=outputs["staging_worker_image"], scheduler_image=outputs["staging_scheduler_image"],
                stage_executor=record_stage, release_profile="full", now=self.now,
            )

        self.assertFalse(receipt.success)
        write_marker.assert_not_called()
        self.assertEqual(stages, [])
        self.assertIn("Full staging verification requires its admitted manifest", " ".join(receipt.errors))

    def _seed_live_state(self, state_dir: Path) -> None:
        from product_ops.deployment.staging_lifecycle import (
            _lifecycle_state_path,
            _terraform_state_paths,
            generate_staging_labels,
            generate_tfvars,
        )

        cfg = StagingConfig(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            project_id=self.project_id,
            region="asia-east1",
            cloud_sql_instance_name="oday-staging-pg",
            cloud_sql_connection_name="oday-staging-proj:asia-east1:oday-staging-pg",
            network_name="oday-staging-vpc",
            subnetwork_name="oday-staging-subnet",
            kms_key_id="projects/oday-staging-proj/locations/asia-east1/keyRings/staging/cryptoKeys/release",
            deployer_service_account_email="deployer@oday-staging-proj.iam.gserviceaccount.com",
            api_image="asia-east1-docker.pkg.dev/proj/repo/api@sha256:" + "c" * 64,
            web_image="asia-east1-docker.pkg.dev/proj/repo/web@sha256:" + "d" * 64,
            worker_image="asia-east1-docker.pkg.dev/proj/repo/worker@sha256:" + "e" * 64,
            scheduler_image="asia-east1-docker.pkg.dev/proj/repo/scheduler@sha256:" + "f" * 64,
            created_at=self.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            owner_task_id="ODP-RUNTIME-RELEASE-STAGING-LIFECYCLE-INTEGRATION-001",
        )
        state_path, tfvars_path, inventory_path = _terraform_state_paths(self.release_id, state_dir)
        state_path.write_text("{}", encoding="utf-8")
        tfvars_path.write_text(json.dumps(generate_tfvars(cfg)), encoding="utf-8")
        labels = generate_staging_labels(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            owner_task_id=cfg.owner_task_id,
            created_at=self.now,
        )
        inventory_path.write_text(
            json.dumps([{
                "type": "google_cloud_run_v2_service",
                "name": "staging-service",
                "id": "staging-service-id",
                "raw_release_id": self.release_id,
                "labels": labels,
                "created_at": cfg.created_at,
                "expires_at": "2026-08-28T06:00:00Z",
            }]),
            encoding="utf-8",
        )
        marker_path = _lifecycle_state_path(self.release_id, state_dir)
        marker_path.write_text(
            json.dumps({
                "schema_version": 1,
                "release_id": self.release_id,
                "status": "created",
                "secret_values_redacted": True,
            }),
            encoding="utf-8",
        )

    def _valid_outputs(self) -> dict[str, Any]:
        from product_ops.deployment.staging_lifecycle import (
            generate_staging_labels,
            get_ephemeral_resource_names,
        )

        names = get_ephemeral_resource_names(self.release_id, self.project_id)
        labels = generate_staging_labels(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            owner_task_id="ODP-RUNTIME-RELEASE-STAGING-LIFECYCLE-INTEGRATION-001",
            created_at=self.now,
        )
        return {
            "release_id": self.release_id,
            "staging_project_id": self.project_id,
            "created_at": "2026-08-27T06:00:00Z",
            "expires_at": "2026-08-28T06:00:00Z",
            "staging_api_uri": "https://staging-api.example.test",
            "staging_web_uri": "https://staging-web.example.test",
            "staging_api_service_name": names["cloud_run_api"],
            "staging_web_service_name": names["cloud_run_web"],
            "staging_web_network_endpoint_group": names["web_neg"],
            "staging_database_name": names["database_name"],
            "staging_database_user": names["database_user"],
            "staging_data_bucket": names["bucket_name"],
            "staging_tenant_id": names["tenant_id"],
            "staging_runtime_service_account": f"{names['sa_runtime']}@{self.project_id}.iam.gserviceaccount.com",
            "staging_web_service_account": f"{names['sa_web']}@{self.project_id}.iam.gserviceaccount.com",
            "staging_worker_service_account": f"{names['sa_worker']}@{self.project_id}.iam.gserviceaccount.com",
            "staging_migration_job_name": names["cloud_run_migration_job"],
            "staging_worker_job_name": names["cloud_run_worker_job"],
            "staging_scheduler_job_name": names["cloud_run_scheduler_job"],
            "staging_scheduler_trigger_name": names["scheduler_job"],
            "staging_admin_bootstrap_job_name": names["cloud_run_admin_bootstrap_job"],
            "staging_admin_account": {
                "username": "staging-admin",
                "initial_secret": names["secret_admin_initial"],
                "initial_version": "1",
                "sign_in_secret": names["secret_admin_sign_in"],
                "sign_in_version": "1",
            },
            "staging_cloud_sql_instance": "oday-staging-pg",
            "staging_api_image": "asia-east1-docker.pkg.dev/proj/repo/api@sha256:" + "c" * 64,
            "staging_web_image": "asia-east1-docker.pkg.dev/proj/repo/web@sha256:" + "d" * 64,
            "staging_worker_image": "asia-east1-docker.pkg.dev/proj/repo/worker@sha256:" + "e" * 64,
            "staging_scheduler_image": "asia-east1-docker.pkg.dev/proj/repo/scheduler@sha256:" + "f" * 64,
            "resource_labels": labels,
            "ownership_manifest": {"labels": labels, "resources": {"api": names["cloud_run_api"]}},
        }

    def test_non_dry_run_requires_outputs_executor_and_live_state(self) -> None:
        from product_ops.deployment.staging_lifecycle import verify_ephemeral_staging

        outputs = self._valid_outputs()
        receipt = verify_ephemeral_staging(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            project_id=self.project_id,
            operator_identity=outputs["staging_runtime_service_account"],
            lifecycle_outputs=outputs,
            now=self.now,
        )

        self.assertFalse(receipt.success)
        self.assertTrue(any("authoritative live stage executor" in error for error in receipt.errors))
        self.assertTrue(any("Terraform state" in error for error in receipt.errors))

    def test_mapping_stage_result_without_explicit_success_fails_closed(self) -> None:
        from product_ops.deployment.staging_lifecycle import verify_ephemeral_staging

        receipt = verify_ephemeral_staging(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            project_id=self.project_id,
            dry_run=True,
            stage_executor=lambda _stage, _context: {},
            now=self.now,
        )

        self.assertFalse(receipt.success)
        self.assertTrue(any("incomplete result" in error for error in receipt.errors))

    def test_sql_rehearsal_uses_bare_verified_foundation_name(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        outputs = self._valid_outputs()
        with patch(
            "product_ops.deployment.staging_lifecycle._live_gcloud",
            side_effect=lambda argv, **kwargs: argv[3] if argv[0] == "iam" else "",
        ) as cloud:
            executor = make_live_rehearsal_executor(
                outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity=outputs["staging_runtime_service_account"],
                cloud_sql_instance=f"{self.project_id}:asia-east1:oday-staging-pg",
            )
            result = executor("backup_restore_drill", {})
        self.assertTrue(result["success"])
        sql_calls = [call.args[0] for call in cloud.call_args_list if call.args[0][0] == "sql"]
        self.assertEqual([argv[1:4] for argv in sql_calls], [
            ["export", "sql", "oday-staging-pg"], ["import", "sql", "oday-staging-pg"],
        ])
        # Restoring into the same release database: the dump drops before it creates.
        self.assertIn("--clean", sql_calls[0])
        self.assertIn("--if-exists", sql_calls[0])
        # ...so the restore runs as the release user that owns those objects
        # (staging deploy 43699516874: "permission denied for schema workflow").
        self.assertIn(f"--user={outputs['staging_database_user']}", sql_calls[1])

    def test_sql_rehearsal_refuses_without_the_release_database_user(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        for value in (None, " "):
            outputs = self._valid_outputs()
            if value is None:
                del outputs["staging_database_user"]
            else:
                outputs["staging_database_user"] = value
            with patch(
                "product_ops.deployment.staging_lifecycle._live_gcloud",
                side_effect=lambda argv, **kwargs: argv[3] if argv[0] == "iam" else "",
            ) as cloud:
                with self.assertRaisesRegex(ValueError, "staging_database_user"):
                    make_live_rehearsal_executor(
                        outputs,
                        project_id=self.project_id,
                        region="asia-east1",
                        operator_identity=outputs["staging_runtime_service_account"],
                        cloud_sql_instance=f"{self.project_id}:asia-east1:oday-staging-pg",
                    )
            self.assertFalse([call for call in cloud.call_args_list if call.args[0][0] == "sql"])

    def test_rollback_probe_tag_meets_cloud_run_minimum_length(self) -> None:
        # Cloud Run refuses a traffic tag shorter than 3 characters
        # (staging deploy 43742101252: "must be at least 3 characters long").
        self.assertGreaterEqual(len(ROLLBACK_PROBE_TAG), 3)
        self.assertRegex(ROLLBACK_PROBE_TAG, r"^[a-z][a-z0-9-]*$")

    def test_rollback_probe_tag_and_revision_fit_cloud_run_limits_for_every_release_name(self) -> None:
        from product_ops.deployment.staging_lifecycle import get_ephemeral_resource_names

        # Cloud Run caps tag plus service name at 46 characters and a revision
        # name at 63; release names are fixed-width, so check a real-shaped
        # release id and the long ones.
        suffix = f"rb-{'0' * 8}-{'a' * 8}"
        self.assertEqual(len(suffix), 20)
        for release_id in ("odp-60cf786952c7", "odp-" + "f" * 12, "odp-" + "f" * 40, "odp-" + "f" * 124):
            names = get_ephemeral_resource_names(release_id, self.project_id)
            for key in ("cloud_run_api", "cloud_run_web"):
                self.assertLessEqual(len(names[key]) + len(ROLLBACK_PROBE_TAG), 46, names[key])
                self.assertLessEqual(len(names[key]) + 1 + len(suffix), 63, names[key])

    def test_rollback_refuses_before_mutation_when_tag_would_not_fit(self) -> None:
        too_long = "s" * (47 - len(ROLLBACK_PROBE_TAG))
        for service_key in ("staging_api_service_name", "staging_web_service_name"):
            with self.subTest(service_key=service_key):
                self._assert_rollback_refused_before_mutation(
                    {**self._valid_outputs(), service_key: too_long}, "too long for the rollback probe tag"
                )

    def test_rollback_refuses_before_mutation_when_revision_would_not_fit(self) -> None:
        # 43 characters still carries the 3-character tag (46 <= 46), but
        # 43 + 1 + 20 = 64 exceeds the 63-character revision name cap.
        too_long = "s" * 43
        self.assertLessEqual(len(too_long) + len(ROLLBACK_PROBE_TAG), 46)
        for service_key in ("staging_api_service_name", "staging_web_service_name"):
            with self.subTest(service_key=service_key):
                self._assert_rollback_refused_before_mutation(
                    {**self._valid_outputs(), service_key: too_long}, "too long for the rollback probe revision"
                )

    def _assert_rollback_refused_before_mutation(self, outputs: dict[str, Any], message: str) -> None:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        with patch(
            "product_ops.deployment.staging_lifecycle._live_gcloud",
            side_effect=lambda argv, **kwargs: argv[3] if argv[0] == "iam" else "token",
        ) as cloud, patch(
            "product_ops.deployment.staging_lifecycle._live_cloud_run_description",
            return_value={"status": {"traffic": [{"revisionName": "s-a", "percent": 100}]}},
        ) as describe, patch(
            "product_ops.deployment.staging_lifecycle._live_cloud_run_v2_request"
        ) as v2:
            executor = make_live_rehearsal_executor(
                outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity=outputs["staging_runtime_service_account"],
            )
            with self.assertRaisesRegex(RuntimeError, message):
                executor("rollback_rehearsal", {})
        # Neither service was read for mutation nor touched in any way.
        v2.assert_not_called()
        describe.assert_not_called()
        self.assertFalse([call for call in cloud.call_args_list if call.args[0][:1] == ["run"]])

    DEPLOYER_TOKEN = "ya29.deployer-secret-access-token"

    @contextmanager
    def _rollback_rehearsal_runtime(
        self,
        *,
        failure: str = "",
        failed_service: str = "api",
        restore_failure: str = "",
        live_image: str = "",
    ) -> Any:
        """Exercise the real executor; only the Cloud Run v2/v1-readback and HTTP boundaries are doubles.

        ``traffic`` is the live allocation in the shape ``gcloud run services
        describe`` reports it (``status.traffic``); v2 PATCH bodies are applied
        to it the way Cloud Run would, so every readback reflects what the
        executor actually sent.
        """
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        outputs = self._valid_outputs()
        failed_name = outputs[f"staging_{failed_service}_service_name"]
        images = {
            outputs[f"staging_{kind}_service_name"]: outputs[f"staging_{kind}_image"] for kind in ("api", "web")
        }
        baseline = {
            outputs[f"staging_{kind}_service_name"]: [
                {"revisionName": f"{outputs[f'staging_{kind}_service_name']}-a", "percent": 70},
                {"revisionName": f"{outputs[f'staging_{kind}_service_name']}-b", "percent": 30},
            ]
            for kind in ("api", "web")
        }
        traffic = {name: [dict(route) for route in routes] for name, routes in baseline.items()}
        trace: list[tuple[str, str]] = []
        requests: list[dict[str, Any]] = []
        operations: dict[str, dict[str, Any]] = {}
        base = f"https://run.googleapis.com/v2/projects/{self.project_id}/locations/asia-east1/services/"

        def describe(kind: str, name: str, **_kwargs: Any) -> dict[str, Any]:
            trace.append(("read", name))
            if name == failed_name and ("restore", name) in trace and restore_failure == "readback":
                raise RuntimeError("restore readback unavailable")
            if name == failed_name and failure == "switch-unreadable" and (
                ("switch", name) in trace and ("restore", name) not in trace
            ):
                raise RuntimeError("switched allocation readback unavailable")
            return {"status": {"traffic": [dict(route) for route in traffic[name]]}}

        def cloud(argv: list[str], **_kwargs: Any) -> str:
            if argv[0] == "iam":
                return argv[3]
            if argv == ["auth", "print-access-token"]:
                return self.DEPLOYER_TOKEN
            raise AssertionError(f"rollback rehearsal must not call gcloud {argv[:3]}")

        def as_v1_status(routes: list[dict[str, Any]]) -> list[dict[str, Any]]:
            status = []
            for route in routes:
                self.assertEqual(route["type"], "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION")
                entry: dict[str, Any] = {"revisionName": route["revision"]}
                if route.get("percent"):
                    entry["percent"] = route["percent"]
                if route.get("tag"):
                    entry["tag"] = route["tag"]
                status.append(entry)
            return status

        def operation(name: str, kind: str) -> dict[str, Any]:
            op_name = f"projects/{self.project_id}/locations/asia-east1/operations/op-{len(operations)}"
            operations[op_name] = {"service": name, "kind": kind, "polls": 0}
            return {"name": op_name, "done": False}

        def v2(method: str, url: str, access_token: str, *, body: Any = None, **_kwargs: Any) -> dict[str, Any]:
            self.assertEqual(access_token, self.DEPLOYER_TOKEN)
            requests.append({"method": method, "url": url, "body": body})
            if "/operations/" in url:
                op_name = url.removeprefix("https://run.googleapis.com/v2/")
                op = operations[op_name]
                op["polls"] += 1
                if op["service"] == failed_name and failure == f"lro-error-{op['kind']}":
                    return {"name": op_name, "done": True, "error": {"code": 9, "message": "revision failed"}}
                if op["service"] == failed_name and failure == f"lro-pending-{op['kind']}":
                    return {"name": op_name, "done": False}
                return {"name": op_name, "done": True, "response": {}}
            path, _, query_text = url.removeprefix(base).partition("?")
            name = path
            self.assertIn(name, images)
            if method == "GET":
                self.assertEqual(query_text, "")
                trace.append(("get", name))
                return {
                    "name": f"projects/{self.project_id}/locations/asia-east1/services/{name}",
                    "template": {
                        "serviceAccount": "runtime@example.iam.gserviceaccount.com",
                        "containers": [{"image": live_image or images[name], "volumeMounts": [
                            {"name": "cloudsql", "mountPath": "/cloudsql"}
                        ]}],
                        "volumes": [{"name": "cloudsql", "cloudSqlInstance": {"instances": ["p:r:i"]}}],
                    },
                    "traffic": [{"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST", "percent": 100}],
                }
            self.assertEqual(method, "PATCH")
            query = dict(item.split("=", 1) for item in query_text.split("&"))
            if query.get("forceNewRevision") == "true":
                self.assertEqual(query, {"forceNewRevision": "true", "updateMask": "template%2Ctraffic"})
                trace.append(("create", name))
                if name == failed_name and failure == "create":
                    raise RuntimeError("probe creation failed")
                traffic[name] = as_v1_status(body["traffic"])
                return operation(name, "create")
            self.assertEqual(query, {"updateMask": "traffic"})
            self.assertEqual(set(body), {"traffic"})
            switching = any(route.get("percent") == 100 and route.get("tag") for route in body["traffic"])
            trace.append(("switch" if switching else "restore", name))
            if name == failed_name:
                if switching and failure == "switch-before":
                    raise RuntimeError("Cloud Run Admin API v2 PATCH failed: TimeoutError")
                if not switching and restore_failure == "command":
                    raise RuntimeError("restore command failed")
                if not switching and restore_failure == "mismatch":
                    # A finished operation is not proof of restored traffic.
                    return operation(name, "restore")
                probe_name = next(route["revision"] for route in body["traffic"] if route.get("tag"))
                probe = {"revisionName": probe_name, "tag": ROLLBACK_PROBE_TAG}
                a, b = (f"{name}-a", f"{name}-b")
                switched_readback = {
                    "switch-unchanged": None,
                    "switch-partial": [{"revisionName": a, "percent": 50}, {**probe, "percent": 50}],
                    "switch-wrong-revision": [{"revisionName": a, "percent": 100}, probe],
                    "switch-malformed": [{**probe, "percent": "all"}],
                    "switch-missing": [],
                    # Legitimate: the former targets stay listed at 0% and the
                    # tag remains a separate tag-only route on the probe.
                    "switch-zero-percent-routes": [
                        {"revisionName": a, "percent": 0},
                        {"revisionName": b, "percent": 0},
                        {"revisionName": probe_name, "percent": 100},
                        probe,
                    ],
                }
                if switching and failure in switched_readback:
                    if switched_readback[failure] is not None:
                        traffic[name] = switched_readback[failure]
                    return operation(name, "switch")
            traffic[name] = as_v1_status(body["traffic"])
            if name == failed_name and switching and failure == "switch-after":
                raise RuntimeError("Cloud Run Admin API v2 PATCH failed: TimeoutError")
            return operation(name, "switch" if switching else "restore")

        def health(kind: str) -> None:
            trace.append(("health", outputs[f"staging_{kind}_service_name"]))
            if kind == failed_service and failure == "health":
                raise RuntimeError("probe health failed")

        def api_health(*_args: Any, **_kwargs: Any) -> dict[str, str]:
            health("api")
            return {"status": "ok"}

        def web_health(*_args: Any, **_kwargs: Any) -> tuple[bool, str]:
            health("web")
            return True, ""

        with patch(
            "product_ops.deployment.staging_lifecycle._live_gcloud", side_effect=cloud
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_cloud_run_description", side_effect=describe
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_cloud_run_v2_request", side_effect=v2
        ), patch(
            "product_ops.deployment.staging_lifecycle._CLOUD_RUN_V2_OPERATION_POLL_SECONDS", 0.01
        ), patch(
            "product_ops.deployment.staging_lifecycle._CLOUD_RUN_V2_OPERATION_TIMEOUT_SECONDS", 0.05
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_identity_token", return_value="token"
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_json_get", side_effect=api_health
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_web_operator_requires_login", side_effect=web_health
        ):
            executor = make_live_rehearsal_executor(
                outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity=outputs["staging_runtime_service_account"],
            )
            yield executor, traffic, baseline, trace, requests, operations

    def _probe_revision(self, service_name: str) -> str:
        return f"{service_name}-rb-{compute_release_hash(self.release_id)}-{self.candidate_sha[:8]}"

    def test_rollback_uses_native_cloud_run_v2_patches_with_pinned_traffic(self) -> None:
        with self._rollback_rehearsal_runtime() as (executor, traffic, baseline, trace, requests, operations):
            result = executor("rollback_rehearsal", {})
        self.assertTrue(result["success"])
        outputs = self._valid_outputs()
        for kind, image_key in (("api", "staging_api_image"), ("web", "staging_web_image")):
            name = outputs[f"staging_{kind}_service_name"]
            probe = self._probe_revision(name)
            self.assertEqual(len(probe.removeprefix(f"{name}-")), 20)
            self.assertLessEqual(len(probe), 63)
            service_requests = [r for r in requests if f"/services/{name}" in r["url"]]
            self.assertEqual(
                [(r["method"], r["url"].partition("?")[2]) for r in service_requests],
                [
                    ("GET", ""),
                    ("PATCH", "forceNewRevision=true&updateMask=template%2Ctraffic"),
                    ("PATCH", "updateMask=traffic"),
                    ("PATCH", "updateMask=traffic"),
                ],
            )
            _get, create, switch, restore = service_requests
            # The probe is the live template (image, Cloud SQL volume) as a new
            # named revision; no route may follow LATEST.
            self.assertEqual(create["body"]["template"]["revision"], probe)
            self.assertEqual(create["body"]["template"]["containers"][0]["image"], outputs[image_key])
            self.assertEqual(create["body"]["template"]["volumes"][0]["name"], "cloudsql")
            pinned = [
                {"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": f"{name}-a", "percent": 70},
                {"type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": f"{name}-b", "percent": 30},
            ]
            probe_route = {
                "type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION", "revision": probe, "tag": ROLLBACK_PROBE_TAG,
            }
            self.assertEqual(create["body"]["traffic"], [*pinned, {**probe_route, "percent": 0}])
            self.assertEqual(switch["body"], {"traffic": [{**probe_route, "percent": 100}]})
            self.assertEqual(restore["body"], {"traffic": [*pinned, {**probe_route, "percent": 0}]})
            # Every PATCH waited for its operation to finish.
            self.assertEqual(
                sorted(op["kind"] for op in operations.values() if op["service"] == name),
                ["create", "restore", "switch"],
            )
            self.assertTrue(all(op["polls"] >= 1 for op in operations.values()))
            # Restored: the approved allocation serves and the probe stays a 0% tag route.
            self.assertCountEqual([r for r in traffic[name] if r.get("percent")], baseline[name])
            self.assertIn({"revisionName": probe, "tag": ROLLBACK_PROBE_TAG}, traffic[name])
            restore_index = trace.index(("restore", name))
            self.assertEqual(trace[restore_index + 1], ("read", name))
            proof = next(p for p in result["rollback_targets"] if p["service"] == name)
            self.assertEqual(proof["rehearsal_revision"], probe)
            self.assertEqual(proof["rollback_target"], sorted([f"{name}-a", f"{name}-b"]))

    def test_rollback_refuses_before_mutation_when_live_image_differs(self) -> None:
        with self._rollback_rehearsal_runtime(live_image="example.test/other@sha256:" + "0" * 64) as (
            executor, traffic, baseline, trace, requests, _operations,
        ):
            with self.assertRaisesRegex(RuntimeError, "image readback does not match"):
                executor("rollback_rehearsal", {})
        self.assertEqual([r["method"] for r in requests], ["GET"])
        self.assertEqual(traffic, baseline)

    def test_rollback_fails_closed_on_operation_error_or_timeout(self) -> None:
        for service in ("api", "web"):
            name = self._valid_outputs()[f"staging_{service}_service_name"]
            for failure, message in (
                ("lro-error-create", "operation failed with status code 9"),
                ("lro-pending-create", "operation did not finish"),
            ):
                with self.subTest(service=service, failure=failure):
                    with self._rollback_rehearsal_runtime(failure=failure, failed_service=service) as (
                        executor, _traffic, _baseline, trace, _requests, _operations,
                    ):
                        with self.assertRaisesRegex(RuntimeError, message) as ctx:
                            executor("rollback_rehearsal", {})
                    self.assertNotIn(self.DEPLOYER_TOKEN, str(ctx.exception))
                    # No switch was attempted, so nothing is restored.
                    self.assertNotIn(("switch", name), trace)
                    self.assertNotIn(("restore", name), trace)
            for failure, message in (
                ("lro-error-switch", "operation failed with status code 9"),
                ("lro-pending-switch", "operation did not finish"),
            ):
                with self.subTest(service=service, failure=failure):
                    with self._rollback_rehearsal_runtime(failure=failure, failed_service=service) as (
                        executor, traffic, baseline, trace, _requests, _operations,
                    ):
                        with self.assertRaisesRegex(RuntimeError, message) as ctx:
                            executor("rollback_rehearsal", {})
                    self.assertNotIn(self.DEPLOYER_TOKEN, str(ctx.exception))
                    self.assertNotIn(("health", name), trace)
                    self.assertEqual(trace[-2:], [("restore", name), ("read", name)])
                    self.assertCountEqual([r for r in traffic[name] if r.get("percent")], baseline[name])

    def test_rollback_restore_operation_failure_fails_closed(self) -> None:
        for service in ("api", "web"):
            for failure in ("lro-error-restore", "lro-pending-restore"):
                with self.subTest(service=service, failure=failure):
                    with self._rollback_rehearsal_runtime(failure=failure, failed_service=service) as (
                        executor, _traffic, _baseline, trace, _requests, _operations,
                    ):
                        with self.assertRaisesRegex(RuntimeError, "rollback target restore failed") as ctx:
                            executor("rollback_rehearsal", {})
                    self.assertNotIn(self.DEPLOYER_TOKEN, str(ctx.exception))
                    self.assertIn(("restore", self._valid_outputs()[f"staging_{service}_service_name"]), trace)

    def test_rollback_restore_ignores_the_tag_only_probe_route(self) -> None:
        """The probe stays a tag-only route (no percent) after restore."""
        with self._rollback_rehearsal_runtime() as (executor, traffic, baseline, trace, _requests, _ops):
            result = executor("rollback_rehearsal", {})
        self.assertTrue(result["success"])
        self.assertEqual(len(result["rollback_targets"]), 2)
        for name, routes in traffic.items():
            self.assertIn({"revisionName": self._probe_revision(name), "tag": ROLLBACK_PROBE_TAG}, routes)
            self.assertCountEqual([r for r in routes if r.get("percent")], baseline[name])
            restore_index = trace.index(("restore", name))
            self.assertEqual(trace[restore_index + 1], ("read", name))

    def test_rollback_reads_back_probe_allocation_before_health(self) -> None:
        for service in ("api", "web"):
            for failure in ("", "switch-zero-percent-routes"):
                with self.subTest(service=service, failure=failure):
                    with self._rollback_rehearsal_runtime(
                        failure=failure, failed_service=service
                    ) as (executor, traffic, baseline, trace, _requests, _ops):
                        result = executor("rollback_rehearsal", {})
                    self.assertTrue(result["success"])
                    for name in traffic:
                        switch_index = trace.index(("switch", name))
                        self.assertEqual(
                            trace[switch_index + 1 : switch_index + 3], [("read", name), ("health", name)]
                        )
                        self.assertCountEqual([r for r in traffic[name] if r.get("percent")], baseline[name])

    def test_rollback_switch_without_probe_allocation_fails_before_health(self) -> None:
        for service in ("api", "web"):
            for failure in (
                "switch-unchanged",
                "switch-partial",
                "switch-wrong-revision",
                "switch-malformed",
                "switch-missing",
                "switch-unreadable",
            ):
                with self.subTest(service=service, failure=failure):
                    with self._rollback_rehearsal_runtime(
                        failure=failure, failed_service=service
                    ) as (executor, traffic, baseline, trace, _requests, _ops):
                        with self.assertRaisesRegex(RuntimeError, "rollback rehearsal switch readback"):
                            executor("rollback_rehearsal", {})
                    name = self._valid_outputs()[f"staging_{service}_service_name"]
                    self.assertNotIn(("health", name), trace)
                    self.assertEqual(trace[-2:], [("restore", name), ("read", name)])
                    for name, routes in traffic.items():
                        self.assertCountEqual([r for r in routes if r.get("percent")], baseline[name])

    def test_rollback_restores_after_uncertain_switch_result(self) -> None:
        for service in ("api", "web"):
            for failure in ("switch-before", "switch-after"):
                with self.subTest(service=service, failure=failure):
                    with self._rollback_rehearsal_runtime(
                        failure=failure, failed_service=service
                    ) as (executor, traffic, baseline, trace, _requests, _ops):
                        with self.assertRaisesRegex(RuntimeError, "TimeoutError"):
                            executor("rollback_rehearsal", {})
                    name = self._valid_outputs()[f"staging_{service}_service_name"]
                    self.assertIn(("restore", name), trace)
                    self.assertNotIn(("health", name), trace)
                    self.assertEqual(trace[-2:], [("restore", name), ("read", name)])
                    for name, routes in traffic.items():
                        self.assertCountEqual([r for r in routes if r.get("percent")], baseline[name])

    def test_rollback_reads_restored_allocation_even_when_health_fails(self) -> None:
        for service in ("api", "web"):
            with self.subTest(service=service):
                with self._rollback_rehearsal_runtime(
                    failure="health", failed_service=service
                ) as (executor, traffic, baseline, trace, _requests, _ops):
                    with self.assertRaisesRegex(RuntimeError, "probe health failed"):
                        executor("rollback_rehearsal", {})
                name = self._valid_outputs()[f"staging_{service}_service_name"]
                self.assertEqual(trace[-2:], [("restore", name), ("read", name)])
                self.assertCountEqual([r for r in traffic[name] if r.get("percent")], baseline[name])

    def test_rollback_restore_failure_is_not_hidden_by_probe_failure(self) -> None:
        for service in ("api", "web"):
            for failure in ("switch-after", "health", ""):
                for restore_failure in ("command", "mismatch", "readback"):
                    with self.subTest(service=service, failure=failure, restore=restore_failure):
                        with self._rollback_rehearsal_runtime(
                            failure=failure, failed_service=service, restore_failure=restore_failure
                        ) as (executor, _traffic, _baseline, trace, _requests, _ops):
                            with self.assertRaisesRegex(RuntimeError, "rollback target (restore failed|readback)"):
                                executor("rollback_rehearsal", {})
                        name = self._valid_outputs()[f"staging_{service}_service_name"]
                        self.assertIn(("restore", name), trace)

    def test_rollback_does_not_restore_before_any_traffic_switch_attempt(self) -> None:
        for service in ("api", "web"):
            with self.subTest(service=service):
                with self._rollback_rehearsal_runtime(
                    failure="create", failed_service=service
                ) as (executor, traffic, baseline, trace, _requests, _ops):
                    with self.assertRaisesRegex(RuntimeError, "probe creation failed"):
                        executor("rollback_rehearsal", {})
                name = self._valid_outputs()[f"staging_{service}_service_name"]
                self.assertNotIn(("switch", name), trace)
                self.assertNotIn(("restore", name), trace)
                self.assertEqual(traffic[name], baseline[name])

    def test_uncertain_rollback_fails_verification_and_preserves_holdable_state(self) -> None:
        for failure, service, error in (
            ("switch-after", "api", "TimeoutError"),
            ("switch-unchanged", "api", "switch readback does not serve the probe revision"),
            ("switch-unchanged", "web", "switch readback does not serve the probe revision"),
            ("lro-error-switch", "web", "operation failed with status code 9"),
        ):
            with self.subTest(failure=failure, service=service):
                self._assert_rollback_failure_holds_verification(failure, service, error)

    def _assert_rollback_failure_holds_verification(self, failure: str, service: str, error: str) -> None:
        from product_ops.deployment import staging_lifecycle as lifecycle

        outputs = self._valid_outputs()
        with tempfile.TemporaryDirectory() as tmpdir, self._rollback_rehearsal_runtime(
            failure=failure, failed_service=service
        ) as (executor, traffic, baseline, _trace, _requests, _ops):
            state_dir = Path(tmpdir)
            self._seed_live_state(state_dir)
            marker_path = lifecycle._lifecycle_state_path(self.release_id, state_dir)
            seeded = json.loads(marker_path.read_text(encoding="utf-8"))
            marker_path.write_text(json.dumps({**seeded, "outputs": outputs}), encoding="utf-8")
            receipt_path = state_dir / "receipt.json"
            receipt = lifecycle.verify_ephemeral_staging(
                release_id=self.release_id,
                candidate_sha=self.candidate_sha,
                manifest_digest=self.manifest_digest,
                project_id=self.project_id,
                state_dir=state_dir,
                operator_identity=outputs["staging_runtime_service_account"],
                lifecycle_outputs=outputs,
                stage_executor=lambda stage, context: (
                    executor(stage, context) if stage == "rollback_rehearsal" else {"success": True}
                ),
                release_profile="core-ops",
                now=self.now,
                receipt_path=receipt_path,
            )
            self.assertFalse(receipt.success)
            self.assertTrue(receipt.remediation_required)
            self.assertEqual(json.loads(marker_path.read_text())["status"], "verification_failed")
            receipt_text = receipt_path.read_text()
            self.assertFalse(json.loads(receipt_text)["success"])
            self.assertNotIn(self.DEPLOYER_TOKEN, receipt_text)
            stage = next(r for r in receipt.resources if r["stage"] == "rollback_rehearsal")
            self.assertEqual(stage["status"], "failed")
            self.assertNotIn("proof", stage)
            self.assertTrue(any("rollback_rehearsal" in item and error in item for item in receipt.errors))
            for name, routes in traffic.items():
                self.assertCountEqual([r for r in routes if r.get("percent")], baseline[name])

    @contextmanager
    def _job_stage_runtime(
        self, *, trigger_state: str = "PAUSED", worker_image: str = "", worker_egress: str = "ALL_TRAFFIC",
        fail_execute: str = "",
    ) -> Any:
        """The real executor; only gcloud and the Cloud Run job description are doubles."""
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        outputs = self._valid_outputs()
        images = {
            outputs["staging_scheduler_job_name"]: outputs["staging_scheduler_image"],
            outputs["staging_worker_job_name"]: worker_image or outputs["staging_worker_image"],
        }
        trace: list[tuple[str, ...]] = []

        def describe(kind: str, name: str, **_kwargs: Any) -> dict[str, Any]:
            self.assertEqual(kind, "job")
            trace.append(("describe", name))
            egress = worker_egress if name == outputs["staging_worker_job_name"] else "ALL_TRAFFIC"
            return {"template": {"template": {"containers": [{"image": images[name]}], "vpcAccess": {"egress": egress}}}}

        def cloud(argv: list[str], **_kwargs: Any) -> str:
            if argv[0] == "iam":
                return argv[3]
            if argv[:3] == ["scheduler", "jobs", "describe"]:
                trace.append(("trigger", argv[3]))
                return trigger_state
            if argv[:3] == ["run", "jobs", "execute"]:
                trace.append(("execute", *argv[3:]))
                if argv[3] == fail_execute:
                    raise RuntimeError("gcloud run jobs execute failed with exit status 1")
                return ""
            raise AssertionError(f"unexpected gcloud call {argv[:3]}")

        with patch(
            "product_ops.deployment.staging_lifecycle._live_gcloud", side_effect=cloud
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_cloud_run_description", side_effect=describe
        ):
            executor = make_live_rehearsal_executor(
                outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity=outputs["staging_runtime_service_account"],
            )
            yield executor, outputs, trace

    def test_scheduler_oneshot_drains_scheduled_work_with_the_release_worker(self) -> None:
        with self._job_stage_runtime() as (executor, outputs, trace):
            result = executor("scheduler_oneshot", {})
        scheduler_job = outputs["staging_scheduler_job_name"]
        worker_job = outputs["staging_worker_job_name"]
        region_project = ("--region=asia-east1", f"--project={self.project_id}")
        self.assertEqual(
            trace,
            [
                ("trigger", outputs["staging_scheduler_trigger_name"]),
                ("describe", scheduler_job),
                ("execute", scheduler_job, *region_project, "--wait", "--quiet"),
                # The worker image and egress are read back before it runs.
                ("describe", worker_job),
                (
                    "execute",
                    worker_job,
                    *region_project,
                    "--args=product_ops/deployment/cloud_run_job_entrypoint.py,worker,--max-jobs,4",
                    "--wait",
                    "--quiet",
                ),
            ],
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["job"], scheduler_job)
        self.assertEqual(result["execution"], "succeeded")
        self.assertEqual(
            result["worker_drain"],
            {
                "job": worker_job,
                "image_digest": outputs["staging_worker_image"],
                "egress": "ALL_TRAFFIC",
                "execution": "succeeded",
                "args": ["product_ops/deployment/cloud_run_job_entrypoint.py", "worker", "--max-jobs", "4"],
            },
        )

    def test_scheduler_oneshot_runs_nothing_unless_the_trigger_is_paused(self) -> None:
        with self._job_stage_runtime(trigger_state="ENABLED") as (executor, outputs, trace):
            with self.assertRaisesRegex(RuntimeError, "not paused"):
                executor("scheduler_oneshot", {})
        self.assertEqual(trace, [("trigger", outputs["staging_scheduler_trigger_name"])])

    def test_scheduler_drain_refuses_an_unverified_worker_before_executing_it(self) -> None:
        for kwargs, message in (
            ({"worker_image": "example.test/other@sha256:" + "0" * 64}, "scheduler drain worker job image readback"),
            ({"worker_egress": "PRIVATE_RANGES_ONLY"}, "scheduler drain worker job live VPC egress"),
        ):
            with self.subTest(**kwargs):
                with self._job_stage_runtime(**kwargs) as (executor, outputs, trace):
                    with self.assertRaisesRegex(RuntimeError, message):
                        executor("scheduler_oneshot", {})
                executed = [entry[1] for entry in trace if entry[0] == "execute"]
                self.assertEqual(executed, [outputs["staging_scheduler_job_name"]])

    def test_scheduler_drain_failure_fails_the_stage(self) -> None:
        outputs = self._valid_outputs()
        with self._job_stage_runtime(fail_execute=outputs["staging_worker_job_name"]) as (executor, _o, trace):
            with self.assertRaisesRegex(RuntimeError, "exit status 1"):
                executor("scheduler_oneshot", {})
        self.assertEqual(trace[-1][:2], ("execute", outputs["staging_worker_job_name"]))

    def test_public_egress_probe_runs_the_canary_args_on_the_verified_worker(self) -> None:
        with self._job_stage_runtime() as (executor, outputs, trace):
            result = executor("public_egress_denied_probe", {})
        worker_job = outputs["staging_worker_job_name"]
        self.assertEqual(
            trace,
            [
                ("describe", worker_job),
                (
                    "execute",
                    worker_job,
                    "--region=asia-east1",
                    f"--project={self.project_id}",
                    "--args=product_ops/deployment/cloud_run_job_entrypoint.py,public-egress-probe",
                    "--wait",
                    "--quiet",
                ),
            ],
        )
        self.assertEqual(
            result,
            {
                "success": True,
                "job": worker_job,
                "image_digest": outputs["staging_worker_image"],
                "egress": "ALL_TRAFFIC",
                "execution": "succeeded",
                "probe": "public_egress_denied",
                "status": "denied",
            },
        )
        with self._job_stage_runtime(worker_egress="PRIVATE_RANGES_ONLY") as (executor, _outputs, trace):
            with self.assertRaisesRegex(RuntimeError, "public egress probe job live VPC egress"):
                executor("public_egress_denied_probe", {})
        self.assertFalse([entry for entry in trace if entry[0] == "execute"])

    def test_provider_readback_uses_the_live_gate_consumer_only_rule(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        outputs = self._valid_outputs()
        disabled = {"mode": "disabled", "configurationValid": True, "connectivityHealthy": False, "live": False}

        def run(provider: dict[str, Any]) -> Any:
            readiness = {"status": "ready", "details": {"provider": provider}}
            with patch(
                "product_ops.deployment.staging_lifecycle._live_gcloud",
                side_effect=lambda argv, **kwargs: argv[3] if argv[0] == "iam" else "",
            ), patch(
                "product_ops.deployment.staging_lifecycle._live_identity_token", return_value="token"
            ), patch(
                "product_ops.deployment.staging_lifecycle._live_json_get",
                side_effect=lambda url, _token, **_kw: readiness if url.endswith("/readiness") else {},
            ):
                executor = make_live_rehearsal_executor(
                    outputs,
                    project_id=self.project_id,
                    region="asia-east1",
                    operator_identity=outputs["staging_runtime_service_account"],
                )
                return executor("external_providers_disabled_readback", {"release_profile": "core-ops"})

        self.assertTrue(run(disabled)["success"])
        with self.assertRaisesRegex(RuntimeError, "external providers are disabled"):
            run({**disabled, "mode": "live", "live": True})

    def test_rehearsal_refreshes_tokens_after_long_running_stage(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        outputs = self._valid_outputs()
        clock = 0
        expires_at: dict[str, int] = {}

        def cloud(argv: list[str], **_kwargs: Any) -> str:
            nonlocal clock
            if argv[0] == "iam":
                return argv[3]
            if argv[:3] in (["sql", "export", "sql"], ["sql", "import", "sql"]):
                clock += 800  # Each command stays within its 900-second timeout.
            return ""

        def identity_token(**_kwargs: Any) -> str:
            token = f"test-token-{len(expires_at)}"
            expires_at[token] = clock + 3600
            return token

        def get(url: str, token: str, **_kwargs: Any) -> dict[str, Any]:
            if clock >= expires_at[token]:
                raise RuntimeError("expired staging transport credential")
            return {
                "status": "ok",
                "details": {"provider": {
                    "mode": "disabled", "configurationValid": True,
                    "connectivityHealthy": False, "live": False,
                }},
            }

        with patch(
            "product_ops.deployment.staging_lifecycle._live_gcloud", side_effect=cloud
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_identity_token", side_effect=identity_token
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_json_get", side_effect=get
        ):
            executor = make_live_rehearsal_executor(
                outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity=outputs["staging_runtime_service_account"],
                cloud_sql_instance=outputs["staging_cloud_sql_instance"],
            )
            self.assertTrue(executor("data_platform_snapshot", {})["success"])
            clock += 2200  # Elapsed worker/scheduler execution before the backup.
            self.assertTrue(executor("backup_restore_drill", {})["success"])
            self.assertGreater(clock, 3600)
            result = executor("external_providers_disabled_readback", {"release_profile": "core-ops"})
        self.assertTrue(result["success"])
        self.assertEqual(len(expires_at), 2)

    def test_sql_rehearsal_rejects_a_different_instance_before_any_api_call(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        outputs = self._valid_outputs()
        with patch("product_ops.deployment.staging_lifecycle._live_gcloud") as cloud:
            with self.assertRaisesRegex(ValueError, "Terraform output handoff"):
                make_live_rehearsal_executor(
                    outputs,
                    project_id=self.project_id,
                    region="asia-east1",
                    operator_identity=outputs["staging_runtime_service_account"],
                    cloud_sql_instance=f"{self.project_id}:asia-east1:other-instance",
                )
            cloud.assert_not_called()

    def test_live_executor_rejects_arbitrary_operator_identity(self) -> None:
        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        outputs = self._valid_outputs()
        with self.assertRaises(ValueError) as ctx:
            make_live_rehearsal_executor(
                outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity="arbitrary@oday-staging-proj.iam.gserviceaccount.com",
            )
        self.assertIn("exactly equal", str(ctx.exception))

    def test_verify_ephemeral_staging_success(self) -> None:
        from product_ops.deployment.staging_lifecycle import (
            REHEARSAL_STAGE_NAMES,
            verify_ephemeral_staging,
        )

        receipt = verify_ephemeral_staging(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            project_id=self.project_id,
            dry_run=True,
            now=self.now,
        )

        self.assertTrue(receipt.success)
        self.assertEqual(receipt.action, "verify")
        self.assertEqual(receipt.release_id, self.release_id)
        self.assertEqual(receipt.candidate_sha, self.candidate_sha)
        self.assertTrue(receipt.metadata.get("secret_values_redacted"))
        self.assertEqual(receipt.metadata.get("external_sources_expected_enabled"), [])
        self.assertEqual(receipt.metadata.get("public_egress"), "default_deny")
        self.assertEqual(receipt.metadata.get("identity_scope"), "release_scoped_least_privilege")
        self.assertEqual(len(receipt.resources), len(REHEARSAL_STAGE_NAMES))
        self.assertTrue(all(r["success"] for r in receipt.resources))

    def test_verify_ephemeral_staging_stage_failure(self) -> None:
        from product_ops.deployment.staging_lifecycle import verify_ephemeral_staging

        def failing_executor(stage: str, context: Mapping[str, Any]) -> bool:
            if stage == "worker_idempotency":
                return False
            return True

        receipt = verify_ephemeral_staging(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            project_id=self.project_id,
            dry_run=True,
            stage_executor=failing_executor,
            now=self.now,
        )

        self.assertFalse(receipt.success)
        self.assertTrue(receipt.remediation_required)
        self.assertTrue(any("worker_idempotency failed" in err for err in receipt.errors))

    # ODP-CORE-OPS-RELEASE-PROFILE-001: staging must serve and verify the
    # admitted profile; a model-less runtime defaulting to full fails closed.

    MODEL_ERROR = (
        "forecastops: MLFLOW_TRACKING_URI_REQUIRED: production model runtime is not configured"
    )
    REGISTRY_REFUSED: tuple[int, dict[str, Any]] = (
        503,
        {
            "error": {
                "code": "LEARNINGHUB_RUNTIME_CONFIGURATION_ERROR",
                "message": "Learning Hub production requires an injected remote MLflow registry",
            }
        },
    )

    @staticmethod
    def _gate_fixtures() -> Any:
        """The live E2E gate's own passing fixtures (real capability evidence)."""

        import importlib.util

        name = "staging_live_e2e_gate_base_fixtures"
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                name, ROOT / "tests/e2e/test_live_e2e_gate.py"
            )
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        return sys.modules[name]

    @classmethod
    def _readiness(cls, profile: str = "core-ops", *, ready: bool = False) -> dict[str, Any]:
        from copy import deepcopy

        payload = deepcopy(cls._gate_fixtures().readiness_payload())
        details = payload["details"]
        details["deploymentMode"] = "staging"
        details["releaseProfile"] = {
            "name": profile,
            "valid": True,
            "modelReadinessClaimed": profile == "full",
            "error": None,
        }
        if not ready:
            models = details["models"]
            models.update(
                {
                    "mode": "mlflow-production-unverified",
                    "productionBindingsReady": False,
                    "autoSeeded": False,
                    "error": cls.MODEL_ERROR,
                    "blockingReasons": ["PRODUCTION_MODEL_BINDINGS_UNVERIFIED"],
                }
            )
            models["capabilities"]["forecastops"].update(
                {
                    "available": False,
                    "reasonCode": "MLFLOW_TRACKING_URI_REQUIRED",
                    "error": "production model runtime is not configured",
                }
            )
        return payload

    @classmethod
    def _registry(cls) -> tuple[int, dict[str, Any]]:
        return 200, cls._gate_fixtures().models_payload()

    @staticmethod
    def _model_failures(
        readiness: dict[str, Any],
        registry: tuple[int, dict[str, Any]],
        expected: str = "core-ops",
        *,
        error: str = "",
    ) -> dict[str, str]:
        from product_ops.deployment.staging_lifecycle import staging_model_gate_checks

        checks = staging_model_gate_checks(
            readiness,
            registry_status=registry[0],
            registry_payload=registry[1],
            registry_error=error,
            expected_profile=expected,
        )
        return {check.name: check.detail for check in checks if not check.ok}

    def test_staging_release_profile_check_accepts_truthful_runtimes(self) -> None:
        from product_ops.deployment.staging_lifecycle import staging_release_profile_errors

        self.assertEqual(
            staging_release_profile_errors(self._readiness(), expected_profile="core-ops"), []
        )
        # core-ops with genuinely verified bindings is not forced to claim absence.
        self.assertEqual(
            staging_release_profile_errors(
                self._readiness(ready=True), expected_profile="core-ops"
            ),
            [],
        )
        self.assertEqual(
            staging_release_profile_errors(
                self._readiness("full", ready=True), expected_profile="full"
            ),
            [],
        )

    def test_staging_release_profile_check_refuses_the_default_full_lie(self) -> None:
        from product_ops.deployment.staging_lifecycle import staging_release_profile_errors

        # The pre-fix staging runtime: no ODP_RELEASE_PROFILE, so full/claimed
        # while the admitted manifest is core-ops and no model exists.
        errors = staging_release_profile_errors(
            self._readiness("full"), expected_profile="core-ops"
        )
        self.assertTrue(any(e.startswith("runtime:release_profile") for e in errors), errors)

    def test_staging_release_profile_check_refuses_mismatches(self) -> None:
        from product_ops.deployment.staging_lifecycle import staging_release_profile_errors

        cases: list[tuple[str, Any, str]] = [
            ("claim", lambda d: d["releaseProfile"].update(modelReadinessClaimed=True),
             "runtime:release_profile"),
            ("invalid", lambda d: d["releaseProfile"].update(valid=False), "runtime:release_profile"),
            ("missing", lambda d: d.pop("releaseProfile"), "runtime:release_profile"),
            ("deployment", lambda d: d.update(deploymentMode="production"), "deploymentMode"),
        ]
        for name, mutate, fragment in cases:
            with self.subTest(name):
                payload = self._readiness()
                mutate(payload["details"])
                errors = staging_release_profile_errors(payload, expected_profile="core-ops")
                self.assertTrue(any(fragment in e for e in errors), errors)

        payload = self._readiness()
        payload["status"] = "degraded"
        self.assertTrue(staging_release_profile_errors(payload, expected_profile="core-ops"))
        for expected in ("dev-admin", "", "bogus"):
            with self.subTest(expected=expected):
                self.assertTrue(
                    staging_release_profile_errors(self._readiness(), expected_profile=expected)
                )

    @classmethod
    def _bound_registry_readiness(cls, profile: str = "core-ops") -> dict[str, Any]:
        """A bound registry whose ForecastOps production alias is not yet verified."""
        payload = cls._readiness(profile)
        models = payload["details"]["models"]
        error = "forecast_revenue_interval: configured MLflow registry has no production alias"
        models["learninghubRegistryBound"] = True
        models["error"] = f"forecastops: PRODUCTION_MODEL_REGISTRY_UNAVAILABLE: {error}"
        models["capabilities"]["forecastops"].update(
            {
                "available": False,
                "reasonCode": "PRODUCTION_MODEL_REGISTRY_UNAVAILABLE",
                "error": error,
            }
        )
        return payload

    def test_staging_model_gate_accepts_truthful_runtimes(self) -> None:
        # core-ops without models: limitation reported, registry really refuses.
        self.assertEqual(self._model_failures(self._readiness(), self.REGISTRY_REFUSED), {})
        # The gate's bound-registry exception: an empty listing is honest.
        bound = self._bound_registry_readiness()
        self.assertEqual(self._model_failures(bound, (200, {"items": [], "count": 0})), {})
        # Claimed bindings (core-ops or full) pass only with the full assertions.
        self.assertEqual(self._model_failures(self._readiness(ready=True), self._registry()), {})
        self.assertEqual(
            self._model_failures(self._readiness("full", ready=True), self._registry(), "full"),
            {},
        )

    def test_staging_model_gate_names_every_assertion_it_ran(self) -> None:
        from product_ops.deployment.staging_lifecycle import staging_model_gate_checks

        def names(readiness: dict[str, Any], registry: tuple[int, dict[str, Any]]) -> set[str]:
            return {
                check.name
                for check in staging_model_gate_checks(
                    readiness,
                    registry_status=registry[0],
                    registry_payload=registry[1],
                    expected_profile="core-ops",
                )
            }

        refused = names(self._readiness(), self.REGISTRY_REFUSED)
        self.assertTrue(
            {
                "runtime:model_limitation_reported",
                "runtime:model_capability:forecastops",
                "runtime:model_capability:avm",
                "runtime:model_no_surrogate_markers",
                "models:registry_refused",
                "models:no_surrogate_markers",
            }
            <= refused,
            refused,
        )
        self.assertNotIn("runtime:model_bindings", refused)
        claimed = names(self._readiness(ready=True), self._registry())
        self.assertTrue(
            {
                "runtime:model_bindings",
                "runtime:model_capability:forecastops",
                "models:registry",
                "models:forecastops:production_alias",
                "models:forecastops:lineage",
                "models:forecastops:artifact_store",
                "models:avm:no_fabricated_alias",
            }
            <= claimed,
            claimed,
        )
        self.assertNotIn("models:registry_refused", claimed)

    def test_staging_model_gate_refuses_missing_models_that_are_not_refused(self) -> None:
        """Branch (a): no readiness claimed, so absence must be truthful end to end."""

        def caps(mutate: Any) -> Any:
            return lambda d: mutate(d["models"]["capabilities"])

        readiness_cases: list[tuple[str, Any, str]] = [
            ("seeded", lambda d: d["models"].update(autoSeeded=True),
             "runtime:model_limitation_reported"),
            ("no-reason", lambda d: d["models"].update(blockingReasons=[]),
             "runtime:model_limitation_reported"),
            ("no-error", lambda d: d["models"].update(error=None),
             "runtime:model_limitation_reported"),
            ("prod-mode", lambda d: d["models"].update(mode="mlflow-production"),
             "runtime:model_limitation_reported"),
            ("no-models", lambda d: d.pop("models"), "runtime:model_limitation_reported"),
            ("unavailable-without-reason",
             caps(lambda c: c["forecastops"].update(reasonCode=None)),
             "runtime:model_capability:forecastops"),
            ("available-with-reason",
             caps(lambda c: c["forecastops"].update(available=True)),
             "runtime:model_capability:forecastops"),
            ("no-capabilities", lambda d: d["models"].pop("capabilities"),
             "runtime:model_capability:forecastops"),
            ("governed-disabled-seeded",
             caps(lambda c: c["avm"]["governedDisabledEvidence"].update(autoSeeded=True)),
             "runtime:model_capability:avm"),
            ("governed-disabled-available", caps(lambda c: c["avm"].update(available=True)),
             "runtime:model_capability:avm"),
            ("surrogate", lambda d: d["models"].update(source="fixture"),
             "runtime:model_no_surrogate_markers"),
        ]
        for name, mutate, check in readiness_cases:
            with self.subTest(name):
                payload = self._readiness()
                mutate(payload["details"])
                self.assertIn(check, self._model_failures(payload, self.REGISTRY_REFUSED))

        bound = self._bound_registry_readiness()
        contradictory = self._readiness()
        contradictory["details"]["models"]["learninghubRegistryBound"] = True
        self.assertIn(
            "runtime:model_capability:forecastops",
            self._model_failures(contradictory, (200, {"items": [], "count": 0})),
        )
        registry_cases: list[tuple[str, dict[str, Any], tuple[int, dict[str, Any]], str]] = [
            # Reports missing models while the registry serves a non-empty listing.
            ("served-versions", self._readiness(), self._registry(), "models:registry_refused"),
            ("served-empty-unbound", self._readiness(), (200, {"items": [], "count": 0}),
             "models:registry_refused"),
            ("bound-but-served", bound, self._registry(), "models:registry_refused"),
            ("forbidden", self._readiness(), (403, {}), "models:registry_refused"),
            ("surrogate-refusal", self._readiness(), (503, {"source": "fixture"}),
             "models:no_surrogate_markers"),
        ]
        for name, payload, registry, check in registry_cases:
            with self.subTest(name):
                self.assertIn(check, self._model_failures(payload, registry))
        self.assertIn(
            "models:registry_refused",
            self._model_failures(self._readiness(), (0, {}), error="URLError"),
        )

    def test_staging_model_gate_holds_claimed_readiness_to_full_assertions(self) -> None:
        """Branch (b): claimed bindings get the full model assertions, no shortcuts."""

        def registry_with(mutate: Any) -> tuple[int, dict[str, Any]]:
            status, payload = self._registry()
            mutate(payload)
            return status, payload

        def fabricated_alias(payload: dict[str, Any]) -> None:
            payload["items"].append(
                {**payload["items"][0], "model_name": "dealroom_avm", "version": "1"}
            )

        for profile in ("core-ops", "full"):
            readiness_cases: list[tuple[str, Any, str]] = [
                ("seeded", lambda d: d["models"].update(autoSeeded=True), "runtime:model_bindings"),
                ("mode", lambda d: d["models"].update(mode="mlflow-production-unverified"),
                 "runtime:model_bindings"),
                ("error", lambda d: d["models"].update(error="degraded"), "runtime:model_bindings"),
                ("no-capabilities", lambda d: d["models"].pop("capabilities"),
                 "runtime:model_capability:forecastops"),
                ("forecastops-unavailable",
                 lambda d: d["models"]["capabilities"]["forecastops"].update(available=False),
                 "runtime:model_capability:forecastops"),
            ]
            for name, mutate, check in readiness_cases:
                with self.subTest(profile=profile, case=name):
                    payload = self._readiness(profile, ready=True)
                    mutate(payload["details"])
                    self.assertIn(check, self._model_failures(payload, self._registry(), profile))

            registry_cases: list[tuple[str, tuple[int, dict[str, Any]], str]] = [
                ("refused", self.REGISTRY_REFUSED, "models:registry"),
                ("empty", (200, {"items": [], "count": 0}), "models:registry"),
                ("no-alias", registry_with(lambda p: p["items"][0].update(aliases=[])),
                 "models:forecastops:production_alias"),
                ("no-lineage", registry_with(lambda p: p["items"][0].pop("approved_by")),
                 "models:forecastops:lineage"),
                ("no-snapshot", registry_with(lambda p: p["items"][0].pop("dataset_snapshot_id")),
                 "models:forecastops:lineage"),
                ("local-artifact",
                 registry_with(lambda p: p["items"][0].update(artifact_uri="file:///tmp/m")),
                 "models:forecastops:artifact_store"),
                ("fabricated-alias", registry_with(fabricated_alias),
                 "models:avm:no_fabricated_alias"),
            ]
            for name, registry, check in registry_cases:
                with self.subTest(profile=profile, case=name):
                    self.assertIn(
                        check,
                        self._model_failures(
                            self._readiness(profile, ready=True), registry, profile
                        ),
                    )

        # full never takes the refusal branch: missing models simply fail.
        failures = self._model_failures(self._readiness("full"), self.REGISTRY_REFUSED, "full")
        self.assertIn("runtime:model_bindings", failures)
        self.assertIn("models:registry", failures)

    def test_live_http_get_returns_refusals_instead_of_raising(self) -> None:
        import io
        import urllib.error
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import _live_http_get

        refusal = urllib.error.HTTPError(
            "https://api.example/api/v1/learninghub/models", 503, "Service Unavailable", {},
            io.BytesIO(json.dumps(self.REGISTRY_REFUSED[1]).encode()),
        )
        with patch("urllib.request.urlopen", side_effect=refusal):
            self.assertEqual(
                _live_http_get("https://api.example/x", "token"),
                (503, self.REGISTRY_REFUSED[1], ""),
            )
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            status, payload, error = _live_http_get("https://api.example/x", "token")
        self.assertEqual((status, payload), (0, {}))
        self.assertIn("URLError", error)

    def _smoke_with_readiness(
        self,
        readiness: dict[str, Any],
        expected: str,
        registry: tuple[int, dict[str, Any]] | None = None,
        *,
        registry_error: str = "",
    ) -> Any:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        outputs = self._valid_outputs()
        registry = self.REGISTRY_REFUSED if registry is None else registry
        registry_reads: list[str] = []

        def describe(kind: str, name: str, **_kwargs: Any) -> dict[str, Any]:
            image = outputs["staging_api_image" if "api" in name else "staging_web_image"]
            return {"spec": {"template": {"containers": [{"image": image}],
                                          "vpcAccess": {"egress": "ALL_TRAFFIC"}}}}

        def json_get(url: str, _token: str, **_kwargs: Any) -> dict[str, Any]:
            if url.endswith("/readiness"):
                return readiness
            if url.endswith("/platform/version"):
                return {"status": "ok", "release_sha": outputs["resource_labels"]["candidate_sha"]}
            return {"status": "ok"}

        def http_get(url: str, _token: str, **_kwargs: Any) -> tuple[int, Any, str]:
            registry_reads.append(url)
            return registry[0], registry[1], registry_error

        with patch(
            "product_ops.deployment.staging_lifecycle._live_gcloud",
            side_effect=lambda argv, **kwargs: argv[3] if argv[0] == "iam" else "",
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_cloud_run_description",
            side_effect=describe,
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_identity_token",
            return_value="token",
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_json_get", side_effect=json_get
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_web_operator_requires_login",
            return_value=(True, ""),
        ), patch(
            "product_ops.deployment.staging_lifecycle._live_http_get", side_effect=http_get
        ):
            executor = make_live_rehearsal_executor(
                outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity=outputs["staging_runtime_service_account"],
            )
            try:
                return executor("api_web_authenticated_smoke", {"release_profile": expected})
            finally:
                self.assertLessEqual(len(registry_reads), 1)
                for url in registry_reads:
                    self.assertEqual(
                        url, outputs["staging_api_uri"].rstrip("/") + "/api/v1/learninghub/models"
                    )

    def test_live_smoke_stage_verifies_the_admitted_profile(self) -> None:
        result = self._smoke_with_readiness(self._readiness(), "core-ops")

        self.assertTrue(result["success"])
        proof = result["release_profile"]
        self.assertEqual((proof["name"], proof["verified"]), ("core-ops", True))
        self.assertIn("runtime:model_limitation_reported", proof["model_checks"])
        self.assertIn("models:registry_refused", proof["model_checks"])

        full = self._smoke_with_readiness(
            self._readiness("full", ready=True), "full", self._registry()
        )
        self.assertIn("models:forecastops:lineage", full["release_profile"]["model_checks"])

    def test_live_smoke_stage_fails_closed_on_a_runtime_defaulting_to_full(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "runtime:release_profile"):
            self._smoke_with_readiness(self._readiness("full"), "core-ops")
        with self.assertRaisesRegex(RuntimeError, "may not run in staging"):
            self._smoke_with_readiness(self._readiness(), "")

    def test_live_smoke_stage_runs_the_model_gate_against_the_live_registry(self) -> None:
        # (a) missing models reported, but the registry still serves versions.
        with self.assertRaisesRegex(RuntimeError, "staging model gate failed: .*models:registry_refused"):
            self._smoke_with_readiness(self._readiness(), "core-ops", self._registry())
        # (a) capability state that is neither bound nor truthfully refused.
        broken = self._readiness()
        broken["details"]["models"]["capabilities"]["forecastops"]["reasonCode"] = None
        with self.assertRaisesRegex(RuntimeError, "runtime:model_capability:forecastops"):
            self._smoke_with_readiness(broken, "core-ops")
        # (b) claimed bindings with seeded models, no capabilities, or no lineage.
        seeded = self._readiness(ready=True)
        seeded["details"]["models"]["autoSeeded"] = True
        with self.assertRaisesRegex(RuntimeError, "runtime:model_bindings"):
            self._smoke_with_readiness(seeded, "core-ops", self._registry())
        bare = self._readiness(ready=True)
        bare["details"]["models"].pop("capabilities")
        with self.assertRaisesRegex(RuntimeError, "runtime:model_capability"):
            self._smoke_with_readiness(bare, "core-ops", self._registry())
        status, models = self._registry()
        models["items"][0].pop("approved_by")
        with self.assertRaisesRegex(RuntimeError, "models:forecastops:lineage"):
            self._smoke_with_readiness(self._readiness(ready=True), "core-ops", (status, models))
        # An unreadable registry is never evidence.
        with self.assertRaisesRegex(RuntimeError, "models:registry_refused"):
            self._smoke_with_readiness(
                self._readiness(), "core-ops", (0, {}), registry_error="URLError"
            )

    def test_live_smoke_stage_never_repeats_a_refused_receipt_value(self) -> None:
        marker = "UNVALIDATED-RECEIPT-VALUE-7f3a"
        cases = [("core-ops", False), ("core-ops", True), ("full", True)]
        for profile, ready in cases:
            for service in ("avm", "heatzone", "sitescore"):
                for field in ("observedCount", "eligibleCount", "measurementStatus"):
                    for value in ({marker: marker}, [marker], marker):
                        with self.subTest(
                            profile=profile, ready=ready, service=service, field=field,
                            kind=type(value).__name__,
                        ):
                            readiness = self._readiness(profile, ready=ready)
                            capability = readiness["details"]["models"]["capabilities"][service]
                            evidence = capability["governedDisabledEvidence"]
                            if field == "measurementStatus":
                                evidence["receiptEvidence"] = {field: value}
                            else:
                                evidence[field] = value
                            with self.assertRaises(RuntimeError) as refused:
                                self._smoke_with_readiness(
                                    readiness, profile, self._registry() if ready else None
                                )
                            message = str(refused.exception)
                            self.assertIn("staging model gate failed: ", message)
                            self.assertIn(f"runtime:model_capability:{service}: ", message)
                            self.assertIn(f"{field}=invalid ", message)
                            self.assertNotIn(marker, message)

    def test_live_verify_requires_the_admitted_release_profile(self) -> None:
        from product_ops.deployment.staging_lifecycle import verify_ephemeral_staging

        outputs = self._valid_outputs()
        for profile in ("", "dev-admin"):
            with self.subTest(profile=profile):
                receipt = verify_ephemeral_staging(
                    release_id=self.release_id,
                    candidate_sha=self.candidate_sha,
                    manifest_digest=self.manifest_digest,
                    project_id=self.project_id,
                    operator_identity=outputs["staging_runtime_service_account"],
                    lifecycle_outputs=outputs,
                    stage_executor=lambda _stage, _context: {"success": True},
                    now=self.now,
                    release_profile=profile,
                )
                self.assertFalse(receipt.success)
                self.assertTrue(
                    any("admitted manifest's release profile" in e for e in receipt.errors)
                )

    def test_generated_tfvars_carry_the_admitted_profile_into_the_module(self) -> None:
        from product_ops.deployment.staging_lifecycle import (
            StagingConfig,
            generate_tfvars,
            validate_staging_config,
            validate_tfvars_against_module,
        )

        base = dict(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            project_id=self.project_id,
            owner_task_id="ODP-CORE-OPS-RELEASE-PROFILE-001",
            kms_key_id="projects/p/locations/asia-east1/keyRings/staging/cryptoKeys/release",
            deployer_service_account_email="deployer@oday-staging-proj.iam.gserviceaccount.com",
            created_at="2026-08-27T06:00:00Z",
        )
        module = Path(__file__).resolve().parents[2] / "infra/terraform/modules/ephemeral_staging"
        tfvars = generate_tfvars(StagingConfig(**base, release_profile="core-ops"), now=self.now)
        self.assertEqual(tfvars["release_profile"], "core-ops")
        self.assertEqual(validate_tfvars_against_module(tfvars, module), [])
        missing = {key: value for key, value in tfvars.items() if key != "release_profile"}
        self.assertTrue(
            any("release_profile" in e for e in validate_tfvars_against_module(missing, module))
        )
        for profile in ("dev-admin", "", "Core-Ops"):
            with self.subTest(profile=profile):
                errors = validate_staging_config(
                    StagingConfig(**base, release_profile=profile), now=self.now
                )
                self.assertTrue(any("release_profile" in e for e in errors), errors)
        main_tf = (module / "main.tf").read_text(encoding="utf-8")
        self.assertEqual(
            main_tf.count('name  = "ODP_RELEASE_PROFILE"'),
            main_tf.count('name  = "ODP_DEPLOY_ENV"'),
        )

    def test_verify_ephemeral_staging_dev_identity_rejection(self) -> None:
        from product_ops.deployment.staging_lifecycle import verify_ephemeral_staging

        receipt = verify_ephemeral_staging(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            project_id=self.project_id,
            operator_identity="dev-smoke-operator@oday-dev-proj.iam.gserviceaccount.com",
            now=self.now,
        )

        self.assertFalse(receipt.success)
        self.assertTrue(any("dev smoke operator identity impersonation" in err for err in receipt.errors))

    def test_hold_ephemeral_staging_success(self) -> None:
        from product_ops.deployment.staging_lifecycle import hold_ephemeral_staging

        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir)
            self._seed_live_state(state_dir)
            receipt = hold_ephemeral_staging(
                release_id=self.release_id,
                project_id=self.project_id,
                owner_task_id="ODP-RUNTIME-RELEASE-STAGING-LIFECYCLE-INTEGRATION-001",
                reason="Investigation of staging migration rehearsal failure",
                ttl_hours=24,
                state_dir=state_dir,
                now=self.now,
            )

        self.assertTrue(receipt.success)
        self.assertEqual(receipt.action, "hold")
        self.assertEqual(receipt.release_id, self.release_id)
        self.assertEqual(len(receipt.resources), 1)
        self.assertEqual(receipt.resources[0]["status"], "retained_for_debugging")
        self.assertEqual(receipt.resources[0]["ttl_hours"], 24)
        self.assertEqual(receipt.resources[0]["expires_at"], "2026-08-28T06:00:00Z")
        self.assertTrue(receipt.metadata.get("secret_values_redacted"))

    def test_hold_retains_a_release_whose_run_failed_after_verification(self) -> None:
        """Staging deploy 44261935709 failed in a step after verify; hold refused 'verified'."""
        from product_ops.deployment import staging_lifecycle as lifecycle

        for status, holdable in (("verified", True), ("verification_failed", True), ("cleaned", False)):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmpdir:
                state_dir = Path(tmpdir)
                self._seed_live_state(state_dir)
                marker_path = lifecycle._lifecycle_state_path(self.release_id, state_dir)
                seeded = json.loads(marker_path.read_text(encoding="utf-8"))
                marker_path.write_text(json.dumps({**seeded, "status": status}), encoding="utf-8")
                receipt = lifecycle.hold_ephemeral_staging(
                    release_id=self.release_id,
                    project_id=self.project_id,
                    owner_task_id="ODP-EPHEMERAL-STAGING-ROLLOUT-001",
                    reason="Automated hold after a staging failure",
                    ttl_hours=24,
                    state_dir=state_dir,
                    now=self.now,
                )
                self.assertEqual(receipt.success, holdable)
                self.assertEqual(receipt.metadata["state_status"], status)
                marker_status = json.loads(marker_path.read_text(encoding="utf-8"))["status"]
                self.assertEqual(marker_status, "held" if holdable else status)
                if not holdable:
                    self.assertTrue(any("lifecycle status 'cleaned'" in item for item in receipt.errors))

    def test_hold_ephemeral_staging_missing_reason(self) -> None:
        from product_ops.deployment.staging_lifecycle import hold_ephemeral_staging

        receipt = hold_ephemeral_staging(
            release_id=self.release_id,
            project_id=self.project_id,
            owner_task_id="ODP-RUNTIME-RELEASE-STAGING-LIFECYCLE-INTEGRATION-001",
            reason="",
            now=self.now,
        )

        self.assertFalse(receipt.success)
        self.assertTrue(any("reason" in err.lower() for err in receipt.errors))

    def test_cli_verify_and_hold_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            create_receipt = Path(tmpdir) / "staging-create.json"
            verify_receipt = Path(tmpdir) / "staging-verify.json"
            hold_receipt = Path(tmpdir) / "staging-hold.json"

            code = main([
                "create",
                "--release-id", self.release_id,
                "--candidate-sha", self.candidate_sha,
                "--manifest-digest", self.manifest_digest,
                "--project-id", self.project_id,
                "--api-image", "asia-east1-docker.pkg.dev/proj/repo/api@sha256:" + "c" * 64,
                "--web-image", "asia-east1-docker.pkg.dev/proj/repo/web@sha256:" + "d" * 64,
                "--worker-image", "asia-east1-docker.pkg.dev/proj/repo/worker@sha256:" + "e" * 64,
                "--scheduler-image", "asia-east1-docker.pkg.dev/proj/repo/scheduler@sha256:" + "f" * 64,
                "--owner-task-id", "ODP-RUNTIME-RELEASE-STAGING-LIFECYCLE-INTEGRATION-001",
                "--release-profile", "core-ops",
                "--kms-key-id", "projects/oday-staging-proj/locations/asia-east1/keyRings/staging/cryptoKeys/release",
                "--deployer-service-account-email", "deployer@oday-staging-proj.iam.gserviceaccount.com",
                "--dry-run",
                "--receipt", str(create_receipt),
            ])
            self.assertEqual(code, 0)
            self.assertTrue(create_receipt.is_file())
            data = json.loads(create_receipt.read_text(encoding="utf-8"))
            self.assertEqual(data["action"], "create")
            self.assertTrue(data["success"])

            code = main([
                "verify",
                "--release-id", self.release_id,
                "--candidate-sha", self.candidate_sha,
                "--manifest-digest", self.manifest_digest,
                "--project-id", self.project_id,
                "--worker-image", "asia-east1-docker.pkg.dev/proj/repo/worker@sha256:" + "e" * 64,
                "--scheduler-image", "asia-east1-docker.pkg.dev/proj/repo/scheduler@sha256:" + "f" * 64,
                "--release-profile", "core-ops",
                "--dry-run",
                "--receipt", str(verify_receipt),
            ])
            self.assertEqual(code, 0)
            self.assertTrue(verify_receipt.is_file())
            data = json.loads(verify_receipt.read_text(encoding="utf-8"))
            self.assertEqual(data["action"], "verify")
            self.assertTrue(data["success"])

            code = main([
                "hold",
                "--release-id", self.release_id,
                "--project-id", self.project_id,
                "--owner-task-id", "ODP-RUNTIME-RELEASE-STAGING-LIFECYCLE-INTEGRATION-001",
                "--reason", "Test hold retention",
                "--ttl-hours", "48",
                "--state-dir", tmpdir,
                "--receipt", str(hold_receipt),
            ])
            self.assertEqual(code, 1)
            self.assertTrue(hold_receipt.is_file())
            data = json.loads(hold_receipt.read_text(encoding="utf-8"))
            self.assertEqual(data["action"], "hold")
            self.assertFalse(data["success"])
            self.assertTrue(any("missing" in error for error in data["errors"]))

    def test_immutable_release_identity_detects_worker_and_scheduler_image_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_root = Path(tmpdir)
            cfg = StagingConfig(
                release_id=self.release_id,
                candidate_sha=self.candidate_sha,
                manifest_digest=self.manifest_digest,
                project_id=self.project_id,
                kms_key_id="projects/oday-staging-proj/locations/asia-east1/keyRings/staging/cryptoKeys/release",
                deployer_service_account_email="deployer@oday-staging-proj.iam.gserviceaccount.com",
                owner_task_id="ODP-RUNTIME-RELEASE-STAGING-LIFECYCLE-INTEGRATION-001",
                worker_image="asia-east1-docker.pkg.dev/proj/repo/worker@sha256:" + "e" * 64,
                scheduler_image="asia-east1-docker.pkg.dev/proj/repo/scheduler@sha256:" + "f" * 64,
                created_at="2026-08-24T12:00:00Z",
            )
            tfvars_path = state_root / f"{self.release_id}.tfvars.json"
            tfvars_path.write_text(json.dumps(generate_tfvars(cfg)), encoding="utf-8")

            # Same config passes
            self.assertEqual(validate_immutable_release_identity(cfg, state_root), [])

            # Changing worker_image fails
            changed_worker = dataclasses_replace(
                cfg, worker_image="asia-east1-docker.pkg.dev/proj/repo/worker@sha256:" + "1" * 64
            )
            errors = validate_immutable_release_identity(changed_worker, state_root)
            self.assertTrue(any("immutable worker_image" in err for err in errors), errors)

            # Changing scheduler_image fails
            changed_scheduler = dataclasses_replace(
                cfg, scheduler_image="asia-east1-docker.pkg.dev/proj/repo/scheduler@sha256:" + "2" * 64
            )
            errors = validate_immutable_release_identity(changed_scheduler, state_root)
            self.assertTrue(any("immutable scheduler_image" in err for err in errors), errors)


def _load_gate_fixtures() -> Any:
    """The live gate's own passing-deployment doubles (tests/e2e)."""

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "staging_live_gate_fixtures", ROOT / "tests/e2e/test_live_e2e_gate_dev_admin.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _staging_gcloud(outputs: Mapping[str, Any], fx: Any, trace: list[list[str]] | None = None) -> Any:
    """A ``_live_gcloud`` double: identity readback, the release's two admin
    secrets (the gate fixtures' initial secret and sign-in password), and an
    empty success for every job execution."""

    account = outputs["staging_admin_account"]
    values = {account["initial_secret"]: fx.INITIAL_PASSWORD, account["sign_in_secret"]: fx.PASSWORD}

    def run(argv: Sequence[str], **_kwargs: Any) -> str:
        if trace is not None:
            trace.append(list(argv))
        if argv[0] == "iam":
            return argv[3]
        if list(argv[:3]) == ["secrets", "versions", "access"]:
            return values[argv[4].removeprefix("--secret=")]
        return ""

    return run


@contextmanager
def _staging_web_origin(fx: Any, outputs: Mapping[str, Any]) -> Any:
    """Serve the gate's Web doubles at the governed staging origin, signed in
    to as the release's own admin account (ODP-EPHEMERAL-STAGING-ROLLOUT-001)."""

    from unittest.mock import patch

    from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

    with patch.object(fx.base, "WEB_URL", STAGING_WEB_PUBLIC_ORIGIN), \
            patch.object(fx, "USERNAME", outputs["staging_admin_account"]["username"]):
        yield


def _staging_cloud_run_description(
    outputs: Mapping[str, Any], *, bootstrap_expires_at: datetime | None = None
) -> Any:
    """A ``_live_cloud_run_description`` double serving release images and bootstrap expiry."""

    from product_ops.deployment import staging_lifecycle as lifecycle

    def describe(kind: str, name: str, **_kwargs: Any) -> dict[str, Any]:
        image = outputs[
            "staging_api_image" if "api" in name
            else "staging_web_image" if "web" in name
            else "staging_worker_image"
        ]
        container_spec: dict[str, Any] = {"image": image}
        if name == outputs["staging_admin_bootstrap_job_name"]:
            container_spec["env"] = [
                {
                    "name": "ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT",
                    "value": lifecycle.format_timestamp(
                        bootstrap_expires_at if bootstrap_expires_at is not None
                        else datetime.now(UTC) + timedelta(hours=24)
                    ),
                }
            ]
        container = {"containers": [container_spec], "vpcAccess": {"egress": "ALL_TRAFFIC"}}
        return {"spec": {"template": container}, "template": {"template": container}}

    return describe


class StagingLiveE2EGateTests(unittest.TestCase):
    """ODP-CORE-OPS-STAGING-LIVE-GATE-001: staging verify runs the complete gate."""

    SMOKE_TOKEN = "staging-smoke-id-token-value"
    API_TOKEN = "staging-api-transport-token-value"
    WEB_TOKEN = "staging-web-transport-token-value"

    @classmethod
    def setUpClass(cls) -> None:
        cls.fx = _load_gate_fixtures()

    def setUp(self) -> None:
        self.release_id = "odp-20260824-001"
        # The gate fixtures serve this SHA from /platform/version.
        self.candidate_sha = self.fx.base.EXPECTED_SHA
        self.manifest_digest = "sha256:" + "b" * 64
        self.project_id = "oday-staging-proj"
        self.now = datetime(2026, 8, 27, 6, 0, 0, tzinfo=UTC)
        self.outputs = EphemeralStagingVerificationAndHoldTests._valid_outputs(self)

    def _core_ops_routes(self, profile: str = "core-ops", **overrides: Any) -> dict[str, Any]:
        readiness = self.fx.missing_model_readiness(profile)
        readiness["details"]["deploymentMode"] = "staging"
        return self.fx.api_routes(
            tenant_id=self.outputs["staging_tenant_id"],
            **{"anon GET /readiness": self.fx.base.response(200, readiness), **overrides}
        )

    def _bootstrap_job_description(
        self,
        outputs: Mapping[str, Any],
        expires_at: datetime | str,
        *,
        dialect: str = "v2",
        egress: str = "ALL_TRAFFIC",
        extra_env: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        from product_ops.deployment.staging_lifecycle import format_timestamp

        expiry_value = format_timestamp(expires_at) if isinstance(expires_at, datetime) else expires_at
        env = [
            {"name": "ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT", "value": expiry_value},
            *extra_env,
        ]
        image = outputs["staging_worker_image"]
        if dialect == "v1":
            egress_annotation = "all-traffic" if egress == "ALL_TRAFFIC" else "private-ranges-only"
            return {
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {"run.googleapis.com/vpc-access-egress": egress_annotation}
                        },
                        "spec": {
                            "template": {
                                "spec": {"containers": [{"image": image, "env": env}]}
                            }
                        },
                    }
                }
            }
        return {
            "template": {
                "template": {
                    "containers": [{"image": image, "env": env}],
                    "vpcAccess": {"egress": egress},
                }
            }
        }

    def _run_stage(
        self,
        routes: dict[str, Any],
        profile: str = "core-ops",
        *,
        worker_ok: bool = True,
        fresh_admin: bool = True,
        web_overrides: Mapping[str, Any] | None = None,
        outputs: Mapping[str, Any] | None = None,
        gate_now: datetime | None = None,
        bootstrap_expires_at: datetime | str | None = None,
        job_descriptions: Mapping[str, Mapping[str, Any]] | None = None,
        extra_context: Mapping[str, Any] | None = None,
    ) -> tuple[Mapping[str, Any], dict[str, Any]]:
        from contextlib import ExitStack
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        active_outputs = dict(self.outputs if outputs is None else outputs)
        seen: dict[str, Any] = {"tokens": [], "clients": [], "gcloud": [], "described": []}
        tokens = {
            lifecycle.staging_smoke_token_audience(self.release_id): self.SMOKE_TOKEN,
            active_outputs["staging_api_uri"]: self.API_TOKEN,
        }
        effective_now = gate_now or datetime.now(UTC)
        default_expiry = (
            bootstrap_expires_at
            if bootstrap_expires_at is not None
            else effective_now + timedelta(hours=24)
        )

        def mint(*, audience: str, operator_identity: str, gcloud_bin: str) -> str:
            seen["tokens"].append((audience, operator_identity))
            return tokens[audience]

        def describe(kind: str, name: str, **_kwargs: Any) -> dict[str, Any]:
            seen["described"].append((kind, name))
            if job_descriptions and name in job_descriptions:
                return dict(job_descriptions[name])
            if name == active_outputs["staging_admin_bootstrap_job_name"]:
                return self._bootstrap_job_description(active_outputs, default_expiry)
            return {"template": {"template": {
                "containers": [{"image": active_outputs["staging_worker_image"]}],
                "vpcAccess": {"egress": "ALL_TRAFFIC"},
            }}}

        def clients(config: Any, *, correlation_id: str) -> Any:
            seen["config"] = config
            seen["clients"].append(correlation_id)
            # The Web as the governed origin serves it: the release admin's
            # password journey (fresh: first-login rotation still pending).
            seen["web"] = self.fx.AdminWeb(
                self.fx.web_routes(**(web_overrides or {})), is_fresh=fresh_admin
            )
            return self.fx.base.FakeHttp(routes), seen["web"]

        def driver(config: Any, *, job: str, region: str, project_id: str, gcloud_bin: str) -> Any:
            seen["driver"] = (job, region, project_id)
            return self.fx.base.FakeWorkerDriver(ok=worker_ok)

        stage_context: dict[str, Any] = {
            "release_profile": profile,
            "manifest_digest": self.manifest_digest,
            **(extra_context or {}),
        }

        with ExitStack() as stack:
            if gate_now is not None:
                frozen = gate_now

                class _FrozenDatetime(datetime):
                    @classmethod
                    def now(cls, tz: Any = None) -> datetime:
                        return frozen if tz is None else frozen.astimezone(tz)

                stack.enter_context(patch.object(lifecycle, "datetime", _FrozenDatetime))
            stack.enter_context(_staging_web_origin(self.fx, active_outputs))
            stack.enter_context(
                patch.object(lifecycle, "_live_gcloud", side_effect=_staging_gcloud(active_outputs, self.fx, seen["gcloud"]))
            )
            stack.enter_context(patch.object(lifecycle, "_live_cloud_run_description", side_effect=describe))
            stack.enter_context(patch.object(lifecycle, "_live_identity_token", side_effect=mint))
            stack.enter_context(patch.object(lifecycle, "_live_gate_clients", side_effect=clients))
            stack.enter_context(patch.object(lifecycle, "_live_gate_worker_driver", side_effect=driver))
            stack.enter_context(patch.object(lifecycle, "_live_gate_correlation_id", return_value=self.fx.base.CORRELATION_ID))
            stack.enter_context(patch.object(lifecycle, "STAGING_LIVE_E2E_POLL_INTERVAL_SECONDS", 0.001))
            executor = lifecycle.make_live_rehearsal_executor(
                active_outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity=active_outputs["staging_runtime_service_account"],
            )
            result = executor("live_e2e_gate", stage_context)
        return result, seen

    def test_the_gate_is_the_last_rehearsal_stage(self) -> None:
        from product_ops.deployment.staging_lifecycle import REHEARSAL_STAGE_NAMES

        self.assertEqual(REHEARSAL_STAGE_NAMES[-1], "live_e2e_gate")
        self.assertEqual(len(set(REHEARSAL_STAGE_NAMES)), 11)

    def test_core_ops_staging_passes_the_complete_gate_with_missing_models_refused(self) -> None:
        from product_ops.deployment.staging_lifecycle import (
            STAGING_SMOKE_ROLES,
            staging_smoke_token_audience,
        )

        result, seen = self._run_stage(self._core_ops_routes())

        self.assertTrue(result["success"], result.get("detail"))
        proof = result["live_e2e_gate"]
        self.assertTrue(proof["ok"])
        names = {check["name"] for check in proof["checks"]}
        # The whole gate ran, not only the model subset staging already had.
        self.assertTrue({
            "config:release_profile_deployment",
            "release:platform_version",
            "runtime:readiness",
            "runtime:persistence",
            "runtime:release_profile",
            "runtime:provider",
            "runtime:model_limitation_reported",
            "auth:anonymous_denied",
            "auth:operator_bootstrap",
            "auth:web_operator_requires_login",
            "models:registry_refused",
            "worker:enqueue",
            "worker:idempotent_replay",
            "worker:drain_trigger",
            "worker:terminal_success",
            "audit:durable_receipt",
            "audit:receipt_integrity",
        } <= names, names)
        self.assertNotIn("runtime:model_bindings", names)
        # ODP-EPHEMERAL-STAGING-ROLLOUT-001: password sign-in is verified on
        # staging with the same journey dev runs, first-login rotation included.
        self.assertTrue({
            "config:dev_admin_account",
            "session:anonymous_session_denied",
            "session:anonymous_api_denied",
            "session:invalid_credentials_refused",
            "session:must_change_enforced",
            "session:first_login_password_rotated",
            "session:password_login",
            "session:session_resolves_account",
            "admin:identity_user_list",
            "admin:bootstrap_audited",
            "admin:bootstrap_principal_bound",
            "session:cross_tenant_denied",
            "admin:foreign_tenant_unmodified_readback",
            "admin:business_shell_denied",
            "session:wrong_role_denied",
            "admin:admin_page_served",
            "session:logout",
            "session:revoked_session_refused",
            "admin:logout_revokes_admin_api",
            "session:html_form_invalid_redirect",
            "session:html_form_password_login",
            "session:html_form_session_resolves_account",
            "admin:html_form_admin_page_served",
            "session:html_form_logout",
            "session:html_form_revoked_session_refused",
        } <= names, names)
        self.assertTrue(seen["web"].password_rotated)
        self.assertEqual(
            proof["release_profile"],
            {"name": "core-ops", "model_readiness_claimed": False, "full_product_acceptance_claimed": False},
        )
        # Inputs come from the release's own Terraform outputs and identity.
        config = seen["config"]
        runtime_sa = self.outputs["staging_runtime_service_account"]
        # No Cloud Run token is minted for the Web: it is reached through the
        # load balancer at the governed origin, as a browser reaches it.
        self.assertEqual(
            sorted(seen["tokens"]),
            sorted([
                (staging_smoke_token_audience(self.release_id), runtime_sa),
                (self.outputs["staging_api_uri"], runtime_sa),
            ]),
        )
        self.assertEqual(config.bearer_token, self.SMOKE_TOKEN)
        self.assertEqual(config.api_transport_token, self.API_TOKEN)
        self.assertEqual(config.web_url, "https://console-staging.oday-plus.com.tw")
        account = self.outputs["staging_admin_account"]
        self.assertEqual(
            (config.bootstrap_admin_username, config.bootstrap_admin_password, config.dev_admin_initial_password),
            (account["username"], self.fx.PASSWORD, self.fx.INITIAL_PASSWORD),
        )
        self.assertEqual((config.dev_admin_username, config.dev_admin_password), ("", ""))
        self.assertEqual(config.dev_admin_denied_role, "cs-lead")
        # The release's bootstrap job runs first, then exactly its two pinned
        # secret versions are read; nothing else.
        executed = [argv for argv in seen["gcloud"] if argv[:3] == ["run", "jobs", "execute"]]
        self.assertEqual([argv[3] for argv in executed], [self.outputs["staging_admin_bootstrap_job_name"]])
        self.assertEqual(
            [argv[3:5] for argv in seen["gcloud"] if argv[:3] == ["secrets", "versions", "access"]],
            [["1", f"--secret={account['initial_secret']}"], ["1", f"--secret={account['sign_in_secret']}"]],
        )
        self.assertLess(
            seen["gcloud"].index(executed[0]),
            next(i for i, argv in enumerate(seen["gcloud"]) if argv[:2] == ["secrets", "versions"]),
        )
        self.assertEqual(
            result["admin_bootstrap"],
            {"job": self.outputs["staging_admin_bootstrap_job_name"], "execution": "succeeded"},
        )
        self.assertEqual(config.expected_deployment, "staging")
        self.assertEqual(config.expected_sha, self.candidate_sha)
        self.assertEqual(config.operator_role, ",".join(STAGING_SMOKE_ROLES))
        self.assertEqual(config.operator_tenant, self.outputs["staging_tenant_id"])
        self.assertEqual((config.external_provider_mode, config.required_provider_ids), ("disabled", ()))
        self.assertEqual(config.expected_manifest_digest, self.manifest_digest)
        self.assertEqual(
            seen["driver"], (self.outputs["staging_worker_job_name"], "asia-east1", self.project_id)
        )

    def test_an_already_rotated_admin_signs_in_directly_on_a_verify_rerun(self) -> None:
        # The bootstrap job is a no-op once the account exists; the gate then
        # signs in with the release's sign-in password without rotating again.
        result, _ = self._run_stage(self._core_ops_routes(), fresh_admin=False)

        self.assertTrue(result["success"], result.get("detail"))
        names = {check["name"] for check in result["live_e2e_gate"]["checks"]}
        self.assertIn("session:password_login", names)
        self.assertNotIn("session:first_login_password_rotated", names)

    def test_expired_bootstrap_job_expiry_repeats_sign_in_using_live_job_describe_and_utc(self) -> None:
        from product_ops.deployment import staging_lifecycle as lifecycle
        from shared.identity import bootstrap as identity_bootstrap

        # No third Python copy of the 72h cap and no verify-wide now plumbing.
        self.assertFalse(hasattr(lifecycle, "STAGING_ADMIN_BOOTSTRAP_MAX_TTL_HOURS"))
        self.assertFalse(hasattr(lifecycle, "_staging_admin_bootstrap_window_expired"))
        self.assertFalse(hasattr(lifecycle, "_context_timestamp"))

        bootstrap_expires_at = self.now + timedelta(hours=72)
        # shared.identity.bootstrap itself still fails closed at >= expiry;
        # expiry validation is unchanged.
        with self.assertRaises(identity_bootstrap.BootstrapRefused) as refused:
            identity_bootstrap.request_from_env(
                {
                    "ODP_IDENTITY_BOOTSTRAP_SECRET": self.fx.INITIAL_PASSWORD,
                    "ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT": lifecycle.format_timestamp(bootstrap_expires_at),
                    "ODP_IDENTITY_BOOTSTRAP_TENANT_ID": self.outputs["staging_tenant_id"],
                    "ODP_IDENTITY_BOOTSTRAP_USERNAME": self.outputs["staging_admin_account"]["username"],
                    "ODP_IDENTITY_BOOTSTRAP_EMAIL": "staging-admin@console-staging.oday-plus.com.tw",
                },
                now=bootstrap_expires_at,
            )
        self.assertEqual(refused.exception.code, "BOOTSTRAP_SECRET_EXPIRED")

        account = self.outputs["staging_admin_account"]
        bootstrap_job = self.outputs["staging_admin_bootstrap_job_name"]
        # Both Cloud Run job describe dialects (v2 template.template and gcloud
        # v1 spec.template.spec.template.spec) plus UTC-offset timestamps work.
        cases = (
            ("v2_exact_boundary", "v2", lifecycle.format_timestamp(bootstrap_expires_at), bootstrap_expires_at),
            ("v1_after_boundary", "v1", lifecycle.format_timestamp(bootstrap_expires_at), bootstrap_expires_at + timedelta(seconds=1)),
            ("v2_long_ttl_100h", "v2", lifecycle.format_timestamp(bootstrap_expires_at), self.now + timedelta(hours=100)),
            ("v1_offset_exact_boundary", "v1", "2026-08-30T14:00:00+08:00", bootstrap_expires_at),
        )
        for label, dialect, raw_expiry, gate_now in cases:
            with self.subTest(case=label):
                job_desc = {
                    bootstrap_job: self._bootstrap_job_description(
                        self.outputs,
                        raw_expiry,
                        dialect=dialect,
                        extra_env=[
                            {
                                "name": "ODP_IDENTITY_BOOTSTRAP_SECRET",
                                "valueFrom" if dialect == "v1" else "valueSource": {
                                    "secretKeyRef": {"name": account["initial_secret"], "key": "1"}
                                },
                            }
                        ],
                    )
                }
                result, seen = self._run_stage(
                    self._core_ops_routes(),
                    fresh_admin=False,
                    gate_now=gate_now,
                    job_descriptions=job_desc,
                    # Stale verify-start timestamp in context must be ignored.
                    extra_context={"now": lifecycle.format_timestamp(bootstrap_expires_at - timedelta(hours=1))},
                )
                self.assertTrue(result["success"], result.get("detail"))
                self.assertEqual([argv for argv in seen["gcloud"] if argv[:3] == ["run", "jobs", "execute"]], [])
                self.assertEqual(seen["described"].count(("job", bootstrap_job)), 1)
                self.assertEqual(
                    [argv[3:5] for argv in seen["gcloud"] if argv[:3] == ["secrets", "versions", "access"]],
                    [["1", f"--secret={account['sign_in_secret']}"]],
                )
                self.assertEqual(seen["config"].dev_admin_initial_password, "")
                self.assertEqual(
                    result["admin_bootstrap"],
                    {"job": bootstrap_job, "execution": "skipped_bootstrap_window_expired"},
                )
                names = {check["name"] for check in result["live_e2e_gate"]["checks"]}
                self.assertIn("session:password_login", names)
                self.assertIn("admin:bootstrap_audited", names)
                self.assertNotIn("session:first_login_password_rotated", names)
                serialized = json.dumps(result)
                self.assertNotIn("ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT", serialized)
                self.assertNotIn(raw_expiry, serialized)

    def test_bootstrap_runs_before_expiry_and_fails_closed_on_unrotated_or_bad_job_describe(self) -> None:
        from product_ops.deployment import staging_lifecycle as lifecycle

        account = self.outputs["staging_admin_account"]
        bootstrap_job = self.outputs["staging_admin_bootstrap_job_name"]
        bootstrap_expires_at = self.now + timedelta(hours=72)

        # Just before the expiry boundary (v1 gcloud describe shape & offset),
        # bootstrap runs once, describes once, and rotates the fresh admin.
        for label, dialect, raw_expiry in (
            ("v2_before_boundary", "v2", lifecycle.format_timestamp(bootstrap_expires_at)),
            ("v1_offset_before_boundary", "v1", "2026-08-30T14:00:00+08:00"),
        ):
            with self.subTest(case=label):
                result, seen = self._run_stage(
                    self._core_ops_routes(),
                    fresh_admin=True,
                    gate_now=bootstrap_expires_at - timedelta(seconds=1),
                    job_descriptions={
                        bootstrap_job: self._bootstrap_job_description(
                            self.outputs, raw_expiry, dialect=dialect
                        )
                    },
                )
                self.assertTrue(result["success"], result.get("detail"))
                executed = [argv for argv in seen["gcloud"] if argv[:3] == ["run", "jobs", "execute"]]
                self.assertEqual([argv[3] for argv in executed], [bootstrap_job])
                self.assertEqual(seen["described"].count(("job", bootstrap_job)), 1)
                self.assertEqual(
                    [argv[3:5] for argv in seen["gcloud"] if argv[:3] == ["secrets", "versions", "access"]],
                    [["1", f"--secret={account['initial_secret']}"], ["1", f"--secret={account['sign_in_secret']}"]],
                )
                self.assertEqual(
                    result["admin_bootstrap"],
                    {"job": bootstrap_job, "execution": "succeeded"},
                )

        # Unrotated / unbootstrapped release past expiry cannot use the expired
        # bootstrap job or initial secret to create/rotate an account.
        result, seen = self._run_stage(
            self._core_ops_routes(),
            fresh_admin=True,
            gate_now=bootstrap_expires_at + timedelta(hours=1),
            bootstrap_expires_at=bootstrap_expires_at,
        )
        self.assertFalse(result["success"])
        self.assertEqual([argv for argv in seen["gcloud"] if argv[:3] == ["run", "jobs", "execute"]], [])
        self.assertEqual(
            [argv[3:5] for argv in seen["gcloud"] if argv[:3] == ["secrets", "versions", "access"]],
            [["1", f"--secret={account['sign_in_secret']}"]],
        )
        failed = {check["name"] for check in result["live_e2e_gate"]["checks"] if not check["ok"]}
        self.assertIn("session:password_login", failed)
        self.assertNotIn("session:first_login_password_rotated", failed)
        for secret in (self.fx.PASSWORD, self.fx.INITIAL_PASSWORD):
            self.assertNotIn(secret, json.dumps(result))

        # Malformed, missing, secret-backed, contradictory, or tampered job
        # descriptions all fail closed before executing bootstrap or reading any secret.
        v1_valid = self._bootstrap_job_description(self.outputs, bootstrap_expires_at, dialect="v1")
        v2_other = self._bootstrap_job_description(
            self.outputs, bootstrap_expires_at + timedelta(hours=1), dialect="v2"
        )
        bad_cases: list[tuple[str, dict[str, Any], str]] = [
            (
                "missing_env",
                {"template": {"template": {"containers": [{"image": self.outputs["staging_worker_image"]}], "vpcAccess": {"egress": "ALL_TRAFFIC"}}}},
                "missing",
            ),
            (
                "empty_env",
                self._bootstrap_job_description(self.outputs, "   "),
                "empty or invalid",
            ),
            (
                "secret_backed_v2",
                {"template": {"template": {
                    "containers": [{
                        "image": self.outputs["staging_worker_image"],
                        "env": [{"name": "ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT", "valueSource": {"secretKeyRef": {"secret": "x"}}}],
                    }],
                    "vpcAccess": {"egress": "ALL_TRAFFIC"},
                }}},
                "non-secret",
            ),
            (
                "secret_backed_v1",
                {
                    "spec": {"template": {
                        "metadata": {"annotations": {"run.googleapis.com/vpc-access-egress": "all-traffic"}},
                        "spec": {"template": {"spec": {"containers": [{
                            "image": self.outputs["staging_worker_image"],
                            "env": [{"name": "ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT", "valueFrom": {"secretKeyRef": {"name": "x", "key": "1"}}}],
                        }]}}},
                    }}
                },
                "non-secret",
            ),
            (
                "malformed_timestamp",
                self._bootstrap_job_description(self.outputs, "tomorrow"),
                "ISO-8601",
            ),
            (
                "naive_timestamp",
                self._bootstrap_job_description(self.outputs, "2026-08-30T06:00:00"),
                "UTC offset",
            ),
            (
                "contradictory_v1_v2",
                {**v1_valid, **v2_other},
                "contradictory",
            ),
            (
                "bad_egress_even_when_expired",
                self._bootstrap_job_description(self.outputs, bootstrap_expires_at, egress="PRIVATE_RANGES_ONLY"),
                "expected ALL_TRAFFIC",
            ),
        ]
        for label, bad_payload, pattern in bad_cases:
            with self.subTest(bad_job=label):
                with self.assertRaisesRegex(RuntimeError, pattern):
                    self._run_stage(
                        self._core_ops_routes(),
                        fresh_admin=False,
                        gate_now=bootstrap_expires_at + timedelta(hours=1),
                        job_descriptions={bootstrap_job: bad_payload},
                    )

    def test_verify_does_not_pass_now_and_live_gate_uses_its_own_utc(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        captured_contexts: dict[str, dict[str, Any]] = {}
        bootstrap_expires_at = self.now + timedelta(hours=72)
        verify_start = bootstrap_expires_at - timedelta(minutes=5)
        gate_now = bootstrap_expires_at

        # Run verify_ephemeral_staging starting before expiry while live_e2e_gate
        # executes at expiry; stage_context must not carry `now`, and live gate
        # must judge against its own UTC clock.
        class _FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return gate_now if tz is None else gate_now.astimezone(tz)

        seen_gcloud: list[list[str]] = []
        tokens = {
            lifecycle.staging_smoke_token_audience(self.release_id): self.SMOKE_TOKEN,
            self.outputs["staging_api_uri"]: self.API_TOKEN,
        }

        def describe(kind: str, name: str, **_kwargs: Any) -> dict[str, Any]:
            if name == self.outputs["staging_admin_bootstrap_job_name"]:
                return self._bootstrap_job_description(self.outputs, bootstrap_expires_at)
            return {"template": {"template": {
                "containers": [{"image": self.outputs["staging_worker_image"]}],
                "vpcAccess": {"egress": "ALL_TRAFFIC"},
            }}}

        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir)
            EphemeralStagingVerificationAndHoldTests._seed_live_state(self, state_dir)
            marker_path = lifecycle._lifecycle_state_path(self.release_id, state_dir)
            seeded = json.loads(marker_path.read_text(encoding="utf-8"))
            marker_path.write_text(json.dumps({**seeded, "outputs": self.outputs}), encoding="utf-8")
            with _staging_web_origin(self.fx, self.outputs), \
                    patch.object(lifecycle, "datetime", _FrozenDatetime), \
                    patch.object(lifecycle, "_live_gcloud", side_effect=_staging_gcloud(self.outputs, self.fx, seen_gcloud)), \
                    patch.object(lifecycle, "_live_cloud_run_description", side_effect=describe), \
                    patch.object(lifecycle, "_live_identity_token", side_effect=lambda *, audience, **kw: tokens[audience]), \
                    patch.object(
                        lifecycle,
                        "_live_gate_clients",
                        side_effect=lambda _cfg, **_kw: (
                            self.fx.base.FakeHttp(self._core_ops_routes()),
                            self.fx.AdminWeb(self.fx.web_routes(), is_fresh=False),
                        ),
                    ), \
                    patch.object(lifecycle, "_live_gate_worker_driver", return_value=self.fx.base.FakeWorkerDriver(ok=True)), \
                    patch.object(lifecycle, "_live_gate_correlation_id", return_value=self.fx.base.CORRELATION_ID), \
                    patch.object(lifecycle, "STAGING_LIVE_E2E_POLL_INTERVAL_SECONDS", 0.001):
                live = lifecycle.make_live_rehearsal_executor(
                    self.outputs,
                    project_id=self.project_id,
                    region="asia-east1",
                    operator_identity=self.outputs["staging_runtime_service_account"],
                )

                def executor(stage: str, context: Mapping[str, Any]) -> Mapping[str, Any]:
                    captured_contexts[stage] = dict(context)
                    return live(stage, context) if stage == "live_e2e_gate" else {"success": True}

                receipt = lifecycle.verify_ephemeral_staging(
                    release_id=self.release_id,
                    candidate_sha=self.candidate_sha,
                    manifest_digest=self.manifest_digest,
                    project_id=self.project_id,
                    state_dir=state_dir,
                    dry_run=False,
                    stage_executor=executor,
                    now=verify_start,
                    operator_identity=self.outputs["staging_runtime_service_account"],
                    lifecycle_outputs=self.outputs,
                    remote_state_verified=True,
                    release_profile="core-ops",
                )
        self.assertTrue(receipt.success, receipt.errors)
        self.assertNotIn("now", captured_contexts["live_e2e_gate"])
        self.assertEqual([argv for argv in seen_gcloud if argv[:3] == ["run", "jobs", "execute"]], [])
        gate_stage = next(row for row in receipt.resources if row["stage"] == "live_e2e_gate")
        self.assertEqual(
            gate_stage["proof"]["admin_bootstrap"],
            {
                "job": self.outputs["staging_admin_bootstrap_job_name"],
                "execution": "skipped_bootstrap_window_expired",
            },
        )

    def test_a_wrong_sign_in_password_fails_the_stage_without_leaking_it(self) -> None:
        def login(body: Any, _headers: Any) -> Any:
            return self.fx.base.response(
                401, {"error": {"code": "AUTH_INVALID_CREDENTIALS", "echo": body.get("password")}}
            )

        result, _ = self._run_stage(self._core_ops_routes(), web_overrides={"anon POST /login": login})

        self.assertFalse(result["success"])
        failed = {check["name"] for check in result["live_e2e_gate"]["checks"] if not check["ok"]}
        self.assertIn("session:password_login", failed)
        self.assertIn("session", result["live_e2e_gate"]["blocking_dependencies"])
        for secret in (self.fx.PASSWORD, self.fx.INITIAL_PASSWORD):
            self.assertNotIn(secret, json.dumps(result))

    def test_a_failed_bootstrap_job_stops_the_stage_before_any_secret_is_read(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        trace: list[list[str]] = []
        fake = _staging_gcloud(self.outputs, self.fx, trace)

        def gcloud(argv: Sequence[str], **kwargs: Any) -> str:
            if list(argv[:4]) == ["run", "jobs", "execute", self.outputs["staging_admin_bootstrap_job_name"]]:
                raise RuntimeError("gcloud run jobs execute failed with exit status 2")
            return fake(argv, **kwargs)

        describe = self._bootstrap_job_description(
            self.outputs, datetime.now(UTC) + timedelta(hours=24)
        )
        with patch.object(lifecycle, "_live_gcloud", side_effect=gcloud), \
                patch.object(lifecycle, "_live_cloud_run_description", return_value=describe), \
                patch.object(lifecycle, "_live_identity_token", side_effect=AssertionError("no token")):
            executor = lifecycle.make_live_rehearsal_executor(
                self.outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity=self.outputs["staging_runtime_service_account"],
            )
            with self.assertRaisesRegex(RuntimeError, "exit status 2"):
                executor("live_e2e_gate", {"release_profile": "core-ops", "manifest_digest": self.manifest_digest})
        self.assertFalse(any(argv[:1] == ["secrets"] for argv in trace))

    def test_the_admin_account_handoff_names_only_this_releases_secrets(self) -> None:
        from product_ops.deployment.staging_lifecycle import (
            get_ephemeral_resource_names,
            validate_staging_outputs,
        )

        def errors(**account: Any) -> list[str]:
            outputs = {
                **self.outputs,
                "staging_admin_account": {**self.outputs["staging_admin_account"], **account},
            }
            return validate_staging_outputs(
                outputs,
                release_id=self.release_id,
                candidate_sha=self.candidate_sha,
                manifest_digest=self.manifest_digest,
                project_id=self.project_id,
            )

        self.assertEqual(errors(), [])
        other = get_ephemeral_resource_names("odp-20260824-002")
        for account, problem in (
            ({"initial_secret": other["secret_admin_initial"]}, "initial_secret"),
            ({"sign_in_secret": "oday-shared-admin-password"}, "sign_in_secret"),
            ({"sign_in_version": "latest"}, "sign_in_version"),
            ({"initial_version": ""}, "initial_version"),
            ({"username": "a b"}, "username"),
        ):
            with self.subTest(problem=problem):
                self.assertTrue(any(problem in error for error in errors(**account)), errors(**account))
        foreign_job = {**self.outputs, "staging_admin_bootstrap_job_name": other["cloud_run_admin_bootstrap_job"]}
        self.assertTrue(any(
            "staging_admin_bootstrap_job_name" in error
            for error in validate_staging_outputs(
                foreign_job,
                release_id=self.release_id,
                candidate_sha=self.candidate_sha,
                manifest_digest=self.manifest_digest,
                project_id=self.project_id,
            )
        ))
        missing = {k: v for k, v in self.outputs.items() if k != "staging_admin_account"}
        self.assertTrue(any(
            "staging_admin_account" in error
            for error in validate_staging_outputs(
                missing,
                release_id=self.release_id,
                candidate_sha=self.candidate_sha,
                manifest_digest=self.manifest_digest,
                project_id=self.project_id,
            )
        ))

    def test_full_profile_is_held_to_the_full_model_assertions(self) -> None:
        result, _ = self._run_stage(self._core_ops_routes("full"), "full")

        self.assertFalse(result["success"])
        failed = {check["name"] for check in result["live_e2e_gate"]["checks"] if not check["ok"]}
        self.assertIn("runtime:model_bindings", failed)
        self.assertIn("runtime:model_bindings", result["detail"])

    def test_each_gate_section_failure_fails_the_stage(self) -> None:
        base = self.fx.base
        cases = {
            "runtime:persistence": dict(routes=self._failed_persistence_routes()),
            "auth:operator_bootstrap": dict(routes=self._core_ops_routes(**{
                "GET /api/v1/operator/bootstrap": base.response(401, {"detail": "UNKNOWN_SERVICE"}),
            })),
            "auth:web_operator_requires_login": dict(
                routes=self._core_ops_routes(),
                web_overrides={"anon GET /operator": base.response(403)},
            ),
            "worker:drain_trigger": dict(routes=self._core_ops_routes(), worker_ok=False),
            "models:registry_refused": dict(routes=self._core_ops_routes(**{
                "GET /api/v1/learninghub/models": base.response(200, {"items": [{"name": "x"}]}),
            })),
        }
        for check, kwargs in cases.items():
            with self.subTest(check=check):
                result, _ = self._run_stage(kwargs.pop("routes"), **kwargs)
                self.assertFalse(result["success"])
                self.assertFalse(result["live_e2e_gate"]["ok"])
                self.assertIn(check, result["detail"])

    def _failed_persistence_routes(self) -> dict[str, Any]:
        readiness = self.fx.missing_model_readiness("core-ops")
        readiness["details"]["deploymentMode"] = "staging"
        readiness["details"]["persistence"]["reachable"] = False
        return self.fx.api_routes(
            tenant_id=self.outputs["staging_tenant_id"],
            **{"anon GET /readiness": self.fx.base.response(200, readiness)},
        )

    def test_a_profile_staging_may_not_serve_never_reaches_the_gate(self) -> None:
        for profile in ("", "dev-admin"):
            with self.subTest(profile=profile):
                with self.assertRaisesRegex(RuntimeError, "may not run in staging"):
                    self._run_stage(self._core_ops_routes(), profile)

    def test_gate_failure_fails_live_verify_and_leaves_the_release_holdable(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        stage_result, _ = self._run_stage(self._failed_persistence_routes())

        def executor(stage: str, _context: Mapping[str, Any]) -> Mapping[str, Any]:
            return stage_result if stage == "live_e2e_gate" else {"success": True}

        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir)
            EphemeralStagingVerificationAndHoldTests._seed_live_state(self, state_dir)
            marker_path = lifecycle._lifecycle_state_path(self.release_id, state_dir)
            seeded = json.loads(marker_path.read_text(encoding="utf-8"))
            marker_path.write_text(json.dumps({**seeded, "outputs": self.outputs}), encoding="utf-8")
            with patch.object(lifecycle, "_write_lifecycle_state", wraps=lifecycle._write_lifecycle_state) as write:
                receipt = lifecycle.verify_ephemeral_staging(
                    release_id=self.release_id,
                    candidate_sha=self.candidate_sha,
                    manifest_digest=self.manifest_digest,
                    project_id=self.project_id,
                    state_dir=state_dir,
                    operator_identity=self.outputs["staging_runtime_service_account"],
                    lifecycle_outputs=self.outputs,
                    stage_executor=executor,
                    now=self.now,
                    release_profile="core-ops",
                )
            marker = json.loads(lifecycle._lifecycle_state_path(self.release_id, state_dir).read_text())

        self.assertFalse(receipt.success)
        self.assertTrue(any(
            error.startswith("Stage live_e2e_gate failed.") and "runtime:persistence" in error
            for error in receipt.errors
        ), receipt.errors)
        stage = next(r for r in receipt.resources if r["stage"] == "live_e2e_gate")
        self.assertEqual(stage["status"], "failed")
        self.assertFalse(stage["proof"]["live_e2e_gate"]["ok"])
        self.assertIn("postgresql", stage["proof"]["live_e2e_gate"]["blocking_dependencies"])
        # The existing hold path accepts a release in this state.
        self.assertEqual(write.call_args.kwargs["status"], "verification_failed")
        self.assertEqual(marker["status"], "verification_failed")

    def test_tokens_and_admin_passwords_never_reach_the_receipt_or_its_errors(self) -> None:
        base = self.fx.base
        echo = {
            "detail": f"Bearer {self.SMOKE_TOKEN}",
            "transport": self.API_TOKEN,
            "password": self.fx.PASSWORD,
            "initial": self.fx.INITIAL_PASSWORD,
        }
        stage_result, _ = self._run_stage(self._core_ops_routes(**{
            "GET /api/v1/operator/bootstrap": base.response(500, echo),
        }))
        self.assertFalse(stage_result["success"])

        from product_ops.deployment.staging_lifecycle import verify_ephemeral_staging

        receipt = verify_ephemeral_staging(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            project_id=self.project_id,
            dry_run=True,
            stage_executor=lambda stage, _c: stage_result if stage == "live_e2e_gate" else True,
            now=self.now,
        )
        published = json.dumps(receipt.to_dict())
        self.assertIn("auth:operator_bootstrap", published)
        for secret in (self.SMOKE_TOKEN, self.API_TOKEN, self.fx.PASSWORD, self.fx.INITIAL_PASSWORD):
            self.assertNotIn(secret, published)
            self.assertNotIn(secret, json.dumps(stage_result))

    def test_an_exception_inside_the_gate_is_reported_by_type_only(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        with patch.object(
            lifecycle._live_e2e_gate(),
            "evaluate_gate",
            side_effect=ValueError(f"boom {self.SMOKE_TOKEN}"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                self._run_stage(self._core_ops_routes())
        self.assertEqual(str(ctx.exception), "live E2E gate could not run: ValueError")

    def test_staging_gate_config_never_reads_dev_inputs_from_the_environment(self) -> None:
        import os
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import staging_live_gate_config

        dev_env = {
            "ODP_DEV_ADMIN_USERNAME": "dev-admin-user",
            "ODP_DEV_ADMIN_PASSWORD": "dev-admin-password",
            "ODP_DEV_ADMIN_CREDENTIAL_BUNDLE": '{"username": "x"}',
            "ODP_DEV_BOOTSTRAP_ADMIN_PASSWORD": "bootstrap-password",
            "ODP_OPERATOR_SMOKE_BEARER_TOKEN": "dev-smoke-token",
            "ODP_API_INVOKER_TOKEN": "dev-invoker-token",
            "ODP_OPERATOR_SMOKE_ROLE": "platform_admin",
            "ODP_RELEASE_PROFILE": "dev-admin",
            "ODP_EXTERNAL_PROVIDER_MODE": "live",
        }
        with patch.dict(os.environ, dev_env):
            config = staging_live_gate_config(
                self.outputs,
                release_profile="core-ops",
                manifest_digest=self.manifest_digest,
                bearer_token=self.SMOKE_TOKEN,
                api_transport_token=self.API_TOKEN,
            )
        rendered = repr(config) + json.dumps(
            {k: v for k, v in vars(config).items() if isinstance(v, str)}
        )
        for value in dev_env.values():
            if value not in {"core-ops", "live"}:
                self.assertNotIn(value, rendered)
        self.assertFalse(config.dev_admin)
        self.assertEqual(config.release_profile, "core-ops")
        self.assertEqual(config.external_provider_mode, "disabled")

    def test_the_worker_driver_executes_the_release_scoped_worker_job(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        config = lifecycle.staging_live_gate_config(
            self.outputs,
            release_profile="core-ops",
            manifest_digest=self.manifest_digest,
            bearer_token=self.SMOKE_TOKEN,
            api_transport_token=self.API_TOKEN,
        )
        driver = lifecycle._live_gate_worker_driver(
            config,
            job=self.outputs["staging_worker_job_name"],
            region="asia-east1",
            project_id=self.project_id,
            gcloud_bin="/opt/gcloud",
        )
        with patch.object(lifecycle._live_e2e_gate(), "_run_subprocess", return_value=(0, "")) as run:
            ok, _detail = driver.drain()
        self.assertTrue(ok)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:5], ["/opt/gcloud", "run", "jobs", "execute", self.outputs["staging_worker_job_name"]])
        self.assertIn(f"--project={self.project_id}", argv)
        self.assertIn("--wait", argv)

    def test_the_api_client_is_private_and_the_web_client_is_the_governed_origin(self) -> None:
        from product_ops.deployment import staging_lifecycle as lifecycle

        config = lifecycle.staging_live_gate_config(
            self.outputs,
            release_profile="core-ops",
            manifest_digest=self.manifest_digest,
            bearer_token=self.SMOKE_TOKEN,
            api_transport_token=self.API_TOKEN,
        )
        api, web = lifecycle._live_gate_clients(config, correlation_id="corr-1")
        self.assertEqual(api._base_url, self.outputs["staging_api_uri"])
        self.assertEqual((api._bearer_token, api._transport_token), (self.SMOKE_TOKEN, self.API_TOKEN))
        # The browser origin behind the load balancer: no Cloud Run token and
        # no application credential (the password form is the only sign-in).
        self.assertEqual(web._base_url, lifecycle.STAGING_WEB_PUBLIC_ORIGIN)
        self.assertNotEqual(web._base_url, self.outputs["staging_web_uri"])
        self.assertEqual((web._bearer_token, web._transport_token), ("", ""))

    # --- the smoke principal is release-scoped Terraform, nothing else ---

    def _api_service_block(self, main_text: str) -> str:
        start = main_text.index('resource "google_cloud_run_v2_service" "staging_api"')
        end = main_text.index('resource "google_cloud_run_v2_service" "staging_web"')
        return main_text[start:end]

    def test_terraform_smoke_principal_matches_the_pinned_python_contract(self) -> None:
        from product_ops.deployment.staging_lifecycle import (
            STAGING_SMOKE_ROLES,
            STAGING_SMOKE_TOKEN_AUDIENCE_PREFIX,
            staging_smoke_token_audience,
        )

        main_text = (MODULE_DIR / "main.tf").read_text(encoding="utf-8")
        audience = re.search(r'smoke_token_audience\s*=\s*"([^"]+)"', main_text)
        self.assertIsNotNone(audience)
        self.assertEqual(audience.group(1), STAGING_SMOKE_TOKEN_AUDIENCE_PREFIX + "${local.release_label}")
        self.assertEqual(
            staging_smoke_token_audience(self.release_id),
            STAGING_SMOKE_TOKEN_AUDIENCE_PREFIX + release_label_value(self.release_id),
        )
        roles = re.search(r"smoke_roles\s*=\s*\[([^\]]*)\]", main_text)
        self.assertIsNotNone(roles)
        self.assertEqual(tuple(re.findall(r'"([^"]+)"', roles.group(1))), STAGING_SMOKE_ROLES)

        api = self._api_service_block(main_text)
        for name, value in (
            ("ODP_AUTH_SERVICE_ISSUER", '"https://accounts.google.com"'),
            ("ODP_AUTH_SERVICE_JWKS_URI", '"https://www.googleapis.com/oauth2/v3/certs"'),
            ("ODP_AUTH_SERVICE_AUDIENCES", "local.smoke_token_audience"),
        ):
            self.assertRegex(api, rf'name\s*=\s*"{name}"\s*\n\s*value\s*=\s*{re.escape(value)}')
        principal_map = re.search(
            r'name\s*=\s*"ODP_AUTH_PRINCIPAL_MAP"\s*\n\s*value\s*=\s*jsonencode\(\{(.*?)\}\)\n', api, re.S
        )
        self.assertIsNotNone(principal_map)
        body = principal_map.group(1)
        # Exactly one principal: this release's runtime account, by numeric id.
        self.assertEqual(re.findall(r"\(([^)]+)\)\s*=", body), ["google_service_account.staging_runtime.unique_id"])
        self.assertIn("roles     = local.smoke_roles", body)
        self.assertIn("tenant_id = local.tenant_id", body)
        self.assertNotIn("var.", body)
        # Only the API verifies application tokens.
        self.assertEqual(main_text.count('"ODP_AUTH_PRINCIPAL_MAP"'), 1)

    def test_the_smoke_principal_adds_no_secret_iam_or_dev_input(self) -> None:
        main_text = (MODULE_DIR / "main.tf").read_text(encoding="utf-8")
        variables_text = (MODULE_DIR / "variables.tf").read_text(encoding="utf-8")
        for forbidden in (
            "ODP_DEV_ADMIN",
            "ODP_OPERATOR_SMOKE",
            "ODP_AUTH_PRINCIPAL_MAP_SECRET",
            "ODP_AUTH_HS256_KEYS",
        ):
            self.assertNotIn(forbidden, main_text)
            self.assertNotIn(forbidden, variables_text)
        # ODP-EPHEMERAL-STAGING-ROLLOUT-001: the deployment bootstrap inputs
        # exist only on the release's own admin bootstrap job, never as a
        # caller variable, and its secret is the release-generated one.
        self.assertNotIn("ODP_IDENTITY_BOOTSTRAP", variables_text)
        bootstrap_start = main_text.index('resource "google_cloud_run_v2_job" "staging_admin_bootstrap"')
        self.assertNotIn("ODP_IDENTITY_BOOTSTRAP", main_text[:bootstrap_start])
        self.assertNotIn("\nresource ", main_text[bootstrap_start + 1:])
        self.assertEqual(
            re.findall(
                r'name = "ODP_IDENTITY_BOOTSTRAP_SECRET"\n\s*value_source \{\n\s*secret_key_ref \{\n'
                r'\s*secret\s*= (\S+)\n\s*version = (\S+)\n',
                main_text,
            ),
            [(
                "google_secret_manager_secret.staging_admin_initial.secret_id",
                "google_secret_manager_secret_version.staging_admin_initial.version",
            )],
        )
        self.assertNotRegex(variables_text, r'variable\s+"[^"]*(smoke|principal)[^"]*"')
        # ODP-STAGING-PASSWORD-RUNTIME-WIRING-261114: the local identity signing
        # key now exists for human password login, but never as a caller input
        # (no dev/prod key cohort can be passed in) and never for the smoke
        # principal: every mount is the release-owned secret's pinned version.
        self.assertNotIn("ODP_IDENTITY_TOKEN_SIGNING_KEY", variables_text)
        self.assertNotRegex(variables_text, r'variable\s+"[^"]*(signing|identity|session|secret)[^"]*"')
        key_mounts = re.findall(
            r'name = "ODP_IDENTITY_TOKEN_SIGNING_KEY"\n\s*value_source \{\n\s*secret_key_ref \{\n'
            r'\s*secret\s*= (\S+)\n\s*version = (\S+)\n',
            main_text,
        )
        self.assertEqual(main_text.count('"ODP_IDENTITY_TOKEN_SIGNING_KEY"'), len(key_mounts))
        self.assertEqual(
            key_mounts,
            [
                (
                    "google_secret_manager_secret.staging_identity_token_signing_key.secret_id",
                    "google_secret_manager_secret_version.staging_identity_token_signing_key.version",
                )
            ]
            * 2,
        )
        principal_map = re.search(r'"ODP_AUTH_PRINCIPAL_MAP"\n\s*value\s*=\s*jsonencode\(\{(.*?)\}\)\n', main_text, re.S)
        self.assertIsNotNone(principal_map)
        self.assertNotIn("identity", principal_map.group(1))
        # The original three release secrets are unchanged and keep their
        # purpose; the only addition is the release-owned local identity key.
        self.assertEqual(
            re.findall(r'resource "google_secret_manager_secret" "(\w+)"', main_text),
            [
                "staging_database_url",
                "staging_cursor_signing_key",
                "staging_web_session",
                "staging_identity_token_signing_key",
                # The release-scoped admin's one-time bootstrap secret and its
                # sign-in password (live gate password journey).
                "staging_admin_initial",
                "staging_admin_sign_in",
            ],
        )
        self.assertEqual(len(re.findall(r'resource "random_password"', main_text)), 6)
        # Signer, cursor and session keys are three distinct secrets: none is
        # reused for another purpose.
        for env_name, secret in (
            ("ODP_INTAKE_CURSOR_SIGNING_KEY", "staging_cursor_signing_key"),
            ("ODP_WEB_SESSION_SECRET", "staging_web_session"),
            ("ODP_IDENTITY_TOKEN_SIGNING_KEY", "staging_identity_token_signing_key"),
        ):
            refs = set(
                re.findall(
                    rf'name = "{env_name}"\n\s*value_source \{{\n\s*secret_key_ref \{{\n'
                    r"\s*secret\s*= google_secret_manager_secret\.(\w+)\.secret_id",
                    main_text,
                )
            )
            self.assertEqual(refs, {secret}, env_name)
        # The verify grants from ODP-STAGING-REHEARSAL-NETWORK-IDENTITY-001 are
        # unchanged; the password-login grants are the last four, each scoped
        # to one release-owned secret or the Cloud SQL client role the runtime
        # account already holds.
        self.assertEqual(
            re.findall(r'resource "google_[a-z0-9_]*iam_member" "(\w+)"', main_text),
            [
                "staging_audit_access",
                "staging_audit_token",
                "staging_runtime_cloudsql",
                "staging_runtime_db_url",
                "staging_runtime_data",
                # Cloud SQL instance SA, release bucket only: backup/restore drill.
                "staging_sql_backup_drill",
                # Optional W3 A/B restore rehearsal instance SAs, release bucket only.
                "staging_sql_restore_rehearsal_ab",
                "deployer_sa_user_runtime",
                "deployer_sa_user_web",
                "deployer_sa_user_worker",
                "deployer_id_token_runtime",
                "staging_web_invokes_api",
                "staging_worker_invokes_api",
                "staging_runtime_invokes_api",
                "staging_runtime_invokes_web",
                # Web only: the console-staging load balancer forwards browsers
                # without a Cloud Run token (the API stays IAM-only).
                "staging_web_public",
                "staging_runtime_publisher",
                "staging_worker_subscriber",
                "staging_runtime_cursor_key",
                "staging_web_session",
                "staging_runtime_identity_signing_key",
                "staging_web_identity_signing_key",
                # The bootstrap job (runtime account) reads only the one-time
                # secret; nothing is granted on the sign-in password.
                "staging_runtime_admin_initial",
                "staging_web_cloudsql",
                "staging_web_db_url",
            ],
        )
        self.assertNotRegex(main_text, r'iam_member" "\w+" \{[^}]*staging_admin_sign_in')
        # Wrong-scope negatives: no project-wide secret access, the worker and
        # deployer never read the signing key, and the smoke principal gains no
        # secret grant.
        self.assertNotRegex(
            main_text,
            r'resource "google_project_iam_member"[^}]*roles/secretmanager',
        )
        identity_members = re.findall(
            r'secret_id = google_secret_manager_secret\.staging_identity_token_signing_key\.secret_id\n'
            r'\s*role\s*= "([^"]+)"\n\s*member\s*= "([^"]+)"',
            main_text,
        )
        self.assertEqual(
            identity_members,
            [
                ("roles/secretmanager.secretAccessor", "serviceAccount:${google_service_account.staging_runtime.email}"),
                ("roles/secretmanager.secretAccessor", "serviceAccount:${google_service_account.staging_web.email}"),
            ],
        )
        project_members = re.findall(
            r'resource "google_project_iam_member" "(\w+)" \{\n\s*project = var\.project_id\n'
            r'\s*role\s*= "([^"]+)"\n\s*member\s*= "([^"]+)"',
            main_text,
        )
        self.assertEqual(
            project_members,
            [
                ("staging_runtime_cloudsql", "roles/cloudsql.client", "serviceAccount:${google_service_account.staging_runtime.email}"),
                ("staging_web_cloudsql", "roles/cloudsql.client", "serviceAccount:${google_service_account.staging_web.email}"),
            ],
        )

    def test_the_smoke_principal_is_a_release_owned_resource_destroyed_with_the_release(self) -> None:
        cfg = StagingConfig(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            project_id=self.project_id,
            owner_task_id="ODP-CORE-OPS-STAGING-LIVE-GATE-001",
            kms_key_id="projects/oday-staging-proj/locations/asia-east1/keyRings/staging/cryptoKeys/release",
            deployer_service_account_email="deployer@oday-staging-proj.iam.gserviceaccount.com",
            created_at="2026-08-27T06:00:00Z",
        )
        names = get_ephemeral_resource_names(self.release_id, self.project_id)
        planned = plan_staging_resources(cfg, now=self.now)
        smoke = [
            resource for resource in planned
            if resource.resource_type == "google_service_account"
            and resource.resource_name == names["sa_runtime"]
        ]
        self.assertEqual(len(smoke), 1)
        self.assertTrue(is_staging_ephemeral_resource(smoke[0].labels, self.release_id))
        # The verify operator (whose tokens the gate uses) is that same account.
        self.assertEqual(
            self.outputs["staging_runtime_service_account"],
            f"{names['sa_runtime']}@{self.project_id}.iam.gserviceaccount.com",
        )


_WEB_CREDENTIAL_HEADERS = frozenset({
    "authorization",
    "cookie",
    "x-operator-role",
    "x-serverless-authorization",
    "x-subject-id",
    "x-tenant-id",
})


@dataclass(frozen=True)
class _PublicWebCall:
    """One request on the governed public Web origin; header names only, no values."""

    stage: str
    password_journey: bool
    method: str
    path: str
    credential_headers: tuple[str, ...]
    status: int
    location: str = ""

    def __str__(self) -> str:
        return (
            f"stage={self.stage} {self.method} {self.path} "
            f"credential_headers={list(self.credential_headers)}"
        )


class _StagingReleaseEdge:
    """One release's private Cloud Run edge plus the API auth boundary.

    Delegates HTTP(S) wire interception to the live gate fixture's shared
    ``UrllibWireTransport`` and ``build_urllib_response`` so Python's real
    ``OpenerDirector``, ``HTTPErrorProcessor``, and the gate's production
    redirect handlers (``_NoRedirect``, ``_SameOriginRedirect``) process every
    3xx/4xx/5xx response and ``urllib.request.urlopen`` is always intercepted.

    Mirrors what Terraform configures for the release: Cloud Run admits a
    caller only on an ID token for the service URL, read from
    ``X-Serverless-Authorization`` when present and otherwise from
    ``Authorization``. The API then authenticates ``Authorization`` itself
    and, for protected paths, trusts only the release smoke audience
    (``ODP_AUTH_SERVICE_AUDIENCES``); any other audience is ``audience_mismatch``.
    Public paths are served without application authentication.
    """

    PUBLIC_PATHS = frozenset({"/readiness", "/platform/health", "/platform/version"})

    def __init__(
        self,
        app: Any,
        *,
        base: Any,
        api_origin: str,
        web_origin: str,
        trusted_audience: str,
        public_web_origin: str = "",
        admin_web: Any = None,
        direct_web_routes: Mapping[str, Any] | None = None,
        public_web_queues: Mapping[str, Sequence[Any]] | None = None,
    ) -> None:
        self.app = app
        self._base = base
        self.api_origin = api_origin.rstrip("/")
        self.web_origin = web_origin.rstrip("/")
        self.trusted_audience = trusted_audience
        self.public_web_origin = public_web_origin.rstrip("/")
        self.admin_web = admin_web
        self.direct_web_routes = dict(direct_web_routes) if direct_web_routes is not None else None
        self.public_web_queues = {
            path: list(responses) for path, responses in (public_web_queues or {}).items()
        }
        self.wire = base.UrllibWireTransport(self._send)
        self.current_stage: str = ""
        # True only while the gate's real ``_check_dev_admin_session`` runs.
        self.in_password_journey = False
        self.password_journey_runs = 0
        self.protected_reads: list[tuple[str, str, str]] = []
        self.direct_web_calls: list[tuple[str, bool, int, str]] = []
        self.public_web_calls: list[_PublicWebCall] = []
        self.unexpected_origin_calls: list[tuple[str, str]] = []

    @contextmanager
    def track_password_journey(self, gate: Any) -> Any:
        """Mark the requests sent by the gate's real password journey, and only those.

        The interval is the execution of ``_check_dev_admin_session`` itself, so
        a request with a journey-looking path sent from anywhere else still
        counts as a public login probe.
        """

        from unittest.mock import patch

        real = gate._check_dev_admin_session

        def tracked(**kwargs: Any) -> Any:
            self.password_journey_runs += 1
            self.in_password_journey = True
            try:
                return real(**kwargs)
            finally:
                self.in_password_journey = False

        with patch.object(gate, "_check_dev_admin_session", tracked):
            yield

    def _record_public(
        self, method: str, path: str, headers: Mapping[str, str], status: int, location: str = ""
    ) -> None:
        self.public_web_calls.append(
            _PublicWebCall(
                stage=self.current_stage,
                password_journey=self.in_password_journey,
                method=method,
                path=path,
                credential_headers=tuple(sorted(_WEB_CREDENTIAL_HEADERS & set(headers))),
                status=status,
                location=location,
            )
        )

    @staticmethod
    def token(audience: str) -> str:
        return f"id-token-aud:{audience}"

    @staticmethod
    def _audience(header: str) -> str:
        token = header.removeprefix("Bearer ")
        return token.removeprefix("id-token-aud:") if token.startswith("id-token-aud:") else ""

    def _send(self, request: Any) -> Any:
        import urllib.parse

        parts = urllib.parse.urlsplit(request.full_url)
        origin = f"{parts.scheme}://{parts.netloc}"
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        headers = {key.lower(): value for key, value in request.header_items()}
        method = request.get_method().upper()
        transport = headers.get("x-serverless-authorization") or headers.get("authorization", "")
        application = headers.get("authorization", "")

        if self.public_web_origin and origin == self.public_web_origin:
            # Every request is recorded with its credential header names, never
            # refused here: an exception inside a stage would be swallowed as a
            # generic stage failure instead of naming the offending request.
            if method == "GET" and path in self.public_web_queues:
                queue = self.public_web_queues[path]
                resp = queue.pop(0) if len(queue) > 1 else queue[0]
                self._record_public(method, path, headers, resp.status, resp.location)
                return self._base.build_urllib_response(request, resp)

            body: Any = None
            if request.data:
                content_type = headers.get("content-type", "").split(";", 1)[0]
                if content_type == "application/x-www-form-urlencoded":
                    body = dict(
                        urllib.parse.parse_qsl(request.data.decode("utf-8"), keep_blank_values=True)
                    )
                else:
                    body = json.loads(request.data.decode("utf-8"))
            resp = self.admin_web.request(
                method,
                path,
                authenticated=False,
                body=body,
                headers=headers,
                follow_redirects=False,
            )
            self._record_public(method, path, headers, resp.status, resp.location)
            return self._base.build_urllib_response(request, resp)

        if origin == self.web_origin and self.direct_web_routes is not None:
            has_valid_transport = self._audience(headers.get("x-serverless-authorization", "")) == self.web_origin
            if not has_valid_transport:
                resp = type(
                    "_R",
                    (),
                    {
                        "status": 403,
                        "payload": {"error": "cloud run invoker denied"},
                        "location": "",
                        "headers": {},
                        "cookies": {},
                    },
                )()
            elif path in self.direct_web_routes:
                resp = self.direct_web_routes[path]
            else:
                raise AssertionError(f"unexpected direct web request: {method} {path}")
            self.direct_web_calls.append(
                (path, has_valid_transport, resp.status, getattr(resp, "location", "") or "")
            )
            return self._base.build_urllib_response(request, resp)

        if origin not in {self.api_origin, self.web_origin}:
            self.unexpected_origin_calls.append((method, request.full_url))
            resp = type(
                "_R",
                (),
                {
                    "status": 403,
                    "payload": {"error": "cloud run invoker denied"},
                    "location": "",
                    "headers": {},
                    "cookies": {},
                },
            )()
            return self._base.build_urllib_response(request, resp)

        status: int
        payload: Mapping[str, Any]
        location = ""
        if self._audience(transport) != origin:
            status, payload = 403, {"error": "cloud run invoker denied"}
        elif origin == self.web_origin:
            status, payload = 200, {"status": "ok"}
        elif parts.path in self.PUBLIC_PATHS:
            response = self.app.request(method, path, authenticated=False)
            status, payload = response.status, response.payload
        elif not application:
            response = self.app.request(method, path, authenticated=False)
            status, payload, location = response.status, response.payload, response.location
        else:
            self.protected_reads.append(
                (path, self._audience(application), self._audience(headers.get("x-serverless-authorization", "")))
            )
            if self._audience(application) != self.trusted_audience:
                status, payload = 401, {"detail": "audience_mismatch"}
            else:
                body = json.loads(request.data.decode("utf-8")) if request.data else None
                response = self.app.request(method, path, authenticated=True, body=body)
                status, payload, location = response.status, response.payload, response.location

        resp = type(
            "_R",
            (),
            {
                "status": status,
                "payload": payload,
                "location": location,
                "headers": {},
                "cookies": {},
            },
        )()
        return self._base.build_urllib_response(request, resp)


class _StagingLifecycleVerifyMixin:
    """Shared staging lifecycle harness for ``verify_ephemeral_staging`` integration tests."""

    fx: Any
    outputs: dict[str, Any]
    release_id: str
    candidate_sha: str
    manifest_digest: str
    project_id: str
    now: datetime

    def _app(self, profile: str = "core-ops", **overrides: Any) -> Any:
        base = self.fx.base
        readiness = self.fx.missing_model_readiness(profile)
        readiness["details"]["deploymentMode"] = "staging"
        return base.FakeHttp(self.fx.api_routes(tenant_id=self.outputs["staging_tenant_id"], **{
            "anon GET /readiness": base.response(200, readiness),
            "anon GET /platform/health": base.response(200, {"status": "ok"}),
            "anon GET /platform/version": base.response(
                200, {"status": "ok", "release_sha": self.candidate_sha, "service": "oday-api"}
            ),
            **overrides,
        }))

    def _edge(self, app: Any, *, trusted_audience: str = "", **edge_kwargs: Any) -> _StagingReleaseEdge:
        from product_ops.deployment.staging_lifecycle import staging_smoke_token_audience

        return _StagingReleaseEdge(
            app,
            base=self.fx.base,
            api_origin=self.outputs["staging_api_uri"],
            web_origin=self.outputs["staging_web_uri"],
            trusted_audience=trusted_audience or staging_smoke_token_audience(self.release_id),
            **edge_kwargs,
        )

    @contextmanager
    def _executor_scope(
        self,
        edge: _StagingReleaseEdge,
        *,
        cloud: _FakeStagingLoadBalancer | None = None,
        patch_web_helpers: bool = True,
        attach_admin_web: bool = False,
        fresh_admin: bool = True,
        bootstrap_expires_at: datetime | None = None,
    ) -> Any:
        """Per-execution LIFO scope owning one Web-origin, lifecycle, and urllib patch layer."""

        from contextlib import ExitStack
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        outputs = self.outputs
        describe = _staging_cloud_run_description(outputs, bootstrap_expires_at=bootstrap_expires_at)
        gcloud_non_compute = _staging_gcloud(outputs, self.fx)

        def gcloud(argv: Sequence[str], **kwargs: Any) -> str:
            if cloud is not None and argv[0] == "compute":
                return cloud(argv, **kwargs)
            return gcloud_non_compute(argv, **kwargs)

        with ExitStack() as stack:
            stack.enter_context(_staging_web_origin(self.fx, outputs))
            if attach_admin_web and edge.admin_web is None:
                edge.admin_web = self.fx.AdminWeb(self.fx.web_routes(), is_fresh=fresh_admin)
            patches: list[tuple[str, dict[str, Any]]] = [
                ("_live_gcloud", {"side_effect": gcloud}),
                ("_live_cloud_run_description", {"side_effect": describe}),
                ("_live_identity_token", {"side_effect": lambda *, audience, **kw: edge.token(audience)}),
                ("_live_gate_worker_driver", {"return_value": self.fx.base.FakeWorkerDriver(ok=True)}),
                ("_live_gate_correlation_id", {"return_value": self.fx.base.CORRELATION_ID}),
                ("STAGING_LIVE_E2E_POLL_INTERVAL_SECONDS", {"new": 0.001}),
            ]
            if cloud is not None:
                patches.extend([
                    ("_live_resolved_addresses", {"return_value": [cloud.ADDRESS]}),
                    ("STAGING_WEB_CUSTOM_DOMAIN_POLL_SECONDS", {"new": 0.0}),
                    ("STAGING_WEB_CUSTOM_DOMAIN_DEADLINE_SECONDS", {"new": 0.0}),
                ])
            if patch_web_helpers:
                real_clients = lifecycle._live_gate_clients

                def clients(config: Any, **kwargs: Any) -> Any:
                    # The API client is the gate's real urllib client; only the Web
                    # origin (the browser redirect check and the password journey)
                    # keeps the gate's own double.
                    api, _web = real_clients(config, **kwargs)
                    return api, self.fx.AdminWeb(self.fx.web_routes(), is_fresh=True)

                patches.extend([
                    ("_live_gate_clients", {"side_effect": clients}),
                    # Web is judged by the gate's own redirect rule, as in `clients`.
                    ("_live_web_operator_requires_login", {"return_value": (True, "")}),
                ])
            for target, kwargs in patches:
                stack.enter_context(patch.object(lifecycle, target, **kwargs))
            stack.enter_context(edge.track_password_journey(lifecycle._live_e2e_gate()))
            stack.enter_context(edge.wire.patch_urllib())
            yield lifecycle.make_live_rehearsal_executor(
                outputs,
                project_id=self.project_id,
                region=cloud.REGION if cloud is not None else "asia-east1",
                operator_identity=outputs["staging_runtime_service_account"],
            )

    def _verify(
        self,
        edge: _StagingReleaseEdge,
        profile: str = "core-ops",
        *,
        real_stages: Sequence[str] = ("api_web_authenticated_smoke", "live_e2e_gate"),
        cloud: _FakeStagingLoadBalancer | None = None,
        patch_web_helpers: bool = True,
        attach_admin_web: bool = False,
        fresh_admin: bool = True,
        bootstrap_expires_at: datetime | None = None,
        status_sink: dict[str, str] | None = None,
    ) -> Any:
        """Live verify with the selected stages running their real code paths."""

        from product_ops.deployment import staging_lifecycle as lifecycle

        real_stage_set = set(real_stages)
        with self._executor_scope(
            edge,
            cloud=cloud,
            patch_web_helpers=patch_web_helpers,
            attach_admin_web=attach_admin_web,
            fresh_admin=fresh_admin,
            bootstrap_expires_at=bootstrap_expires_at,
        ) as live:
            def executor(stage: str, context: Mapping[str, Any]) -> Mapping[str, Any]:
                if stage not in real_stage_set:
                    return {"success": True}
                edge.current_stage = stage
                try:
                    return live(stage, context)
                finally:
                    edge.current_stage = ""

            with tempfile.TemporaryDirectory() as tmpdir:
                state_dir = Path(tmpdir)
                EphemeralStagingVerificationAndHoldTests._seed_live_state(self, state_dir)  # type: ignore[arg-type]
                marker_path = lifecycle._lifecycle_state_path(self.release_id, state_dir)
                seeded = json.loads(marker_path.read_text(encoding="utf-8"))
                marker_path.write_text(json.dumps({**seeded, "outputs": self.outputs}), encoding="utf-8")
                receipt = lifecycle.verify_ephemeral_staging(
                    release_id=self.release_id,
                    candidate_sha=self.candidate_sha,
                    manifest_digest=self.manifest_digest,
                    project_id=self.project_id,
                    state_dir=state_dir,
                    operator_identity=self.outputs["staging_runtime_service_account"],
                    lifecycle_outputs=self.outputs,
                    stage_executor=executor,
                    now=self.now,
                    release_profile=profile,
                )
                if status_sink is not None:
                    status_sink["status"] = json.loads(marker_path.read_text(encoding="utf-8"))["status"]
                return receipt

    def _stage(self, receipt: Any, name: str) -> Mapping[str, Any]:
        return next(row for row in receipt.resources if row["stage"] == name)


class StagingSmokeAudienceIntegrationTests(unittest.TestCase, _StagingLifecycleVerifyMixin):
    """Review P2: both the smoke stage and the live gate read protected API
    paths, so both must send the release smoke bearer with the API transport
    token apart, end to end through ``verify_ephemeral_staging``."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.fx = _load_gate_fixtures()

    def setUp(self) -> None:
        StagingLiveE2EGateTests.setUp(self)

    def test_both_stages_read_protected_paths_as_the_smoke_principal(self) -> None:
        from product_ops.deployment.staging_lifecycle import staging_smoke_token_audience

        edge = self._edge(self._app())
        receipt = self._verify(edge)

        self.assertTrue(receipt.success, receipt.errors)
        self.assertEqual(self._stage(receipt, "api_web_authenticated_smoke")["status"], "passed")
        self.assertTrue(self._stage(receipt, "live_e2e_gate")["proof"]["live_e2e_gate"]["ok"])
        smoke = staging_smoke_token_audience(self.release_id)
        api = self.outputs["staging_api_uri"]
        model_reads = [read for read in edge.protected_reads if read[0] == "/api/v1/learninghub/models"]
        # The smoke stage's model read and the gate's both happened, each
        # with the smoke bearer and the API token as transport only.
        self.assertEqual(model_reads, [("/api/v1/learninghub/models", smoke, api)] * 2)
        self.assertTrue(edge.protected_reads)
        self.assertEqual({(app, transport) for _path, app, transport in edge.protected_reads}, {(smoke, api)})

    def test_the_smoke_stage_reads_a_bound_registry_for_full(self) -> None:
        # full (or a registry-bound core-ops) serves models only to an
        # authenticated principal with model VIEW; healthy models must pass.
        readiness = EphemeralStagingVerificationAndHoldTests._readiness("full", ready=True)
        status, models = EphemeralStagingVerificationAndHoldTests._registry()
        base = self.fx.base
        edge = self._edge(self._app(**{
            "anon GET /readiness": base.response(200, readiness),
            "GET /api/v1/learninghub/models": base.response(status, models),
        }))

        with self._executor_scope(edge) as live:
            result = live("api_web_authenticated_smoke", {"release_profile": "full"})

        self.assertTrue(result["success"])
        self.assertIn("models:registry", result["release_profile"]["model_checks"])

    def test_an_api_trusting_another_audience_fails_both_stages_and_verify(self) -> None:
        from product_ops.deployment.staging_lifecycle import staging_smoke_token_audience

        edge = self._edge(self._app(), trusted_audience=staging_smoke_token_audience("odp-20260824-002"))
        receipt = self._verify(edge)

        self.assertFalse(receipt.success)
        smoke_stage = self._stage(receipt, "api_web_authenticated_smoke")
        self.assertEqual(smoke_stage["status"], "failed")
        self.assertTrue(any(
            error.startswith("Stage api_web_authenticated_smoke") and "models:registry_refused" in error
            for error in receipt.errors
        ), receipt.errors)
        gate_stage = self._stage(receipt, "live_e2e_gate")
        self.assertEqual(gate_stage["status"], "failed")
        self.assertIn("auth:operator_bootstrap", json.dumps(receipt.errors))

    def test_the_api_token_as_application_bearer_is_refused(self) -> None:
        """The pre-fix read shape: API-audience token in Authorization only."""

        from product_ops.deployment.staging_lifecycle import _live_http_get

        status, models = EphemeralStagingVerificationAndHoldTests._registry()
        edge = self._edge(self._app(**{
            "GET /api/v1/learninghub/models": self.fx.base.response(status, models),
        }))
        api = self.outputs["staging_api_uri"]
        url = api + "/api/v1/learninghub/models"
        with edge.wire.patch_urllib():
            refused = _live_http_get(url, edge.token(api))
            served = _live_http_get(
                url,
                edge.token(edge.trusted_audience),
                transport_token=edge.token(api),
            )
            # The smoke bearer alone never passes Cloud Run.
            no_transport = _live_http_get(url, edge.token(edge.trusted_audience))
        self.assertEqual((refused[0], refused[1]), (401, {"detail": "audience_mismatch"}))
        self.assertEqual((served[0], served[1]), (status, models))
        self.assertEqual(no_transport[0], 403)


class StagingWorkerIdempotencyStageTests(unittest.TestCase):
    """ODP-STAGING-WORKER-IDEMPOTENCY-SELF-ENQUEUE-001: the worker stage feeds itself.

    The fake worker job behaves like ``--max-jobs 1 --require-job``: it fails
    when nothing has been enqueued and otherwise moves the probe job to
    ``succeeded``. Nothing earlier in these tests enqueues.
    """

    SMOKE_TOKEN = StagingLiveE2EGateTests.SMOKE_TOKEN
    API_TOKEN = StagingLiveE2EGateTests.API_TOKEN
    WEB_TOKEN = StagingLiveE2EGateTests.WEB_TOKEN

    @classmethod
    def setUpClass(cls) -> None:
        cls.fx = _load_gate_fixtures()

    def setUp(self) -> None:
        StagingLiveE2EGateTests.setUp(self)
        self.worker = {"queued": 0, "executions": 0}

    def _routes(self, *, processed_status: str = "succeeded", **overrides: Any) -> dict[str, Any]:
        base = self.fx.base
        worker = self.worker

        def job_readback(_body: Any, _headers: Any) -> Any:
            status = processed_status if worker["executions"] else "queued"
            return base.terminal_job(
                base.JOB_ID, status=status, attempts=worker["executions"],
                tenant_id=self.outputs["staging_tenant_id"],
            )

        return StagingLiveE2EGateTests._core_ops_routes(self, **{
            f"GET /api/v1/jobs/{base.JOB_ID}": job_readback,
            **overrides,
        })

    def _run_stage(
        self,
        routes: dict[str, Any] | None = None,
        *,
        claims: bool = True,
        run_worker: Any = None,
        clock: Any = None,
        worker_deadline_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
    ) -> tuple[Mapping[str, Any], dict[str, Any]]:
        from contextlib import ExitStack
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        stage_clock = clock if clock is not None else self.fx.base.FakeClock()
        seen: dict[str, Any] = {
            "events": [],
            "tokens": [],
            "correlation": [],
            "enqueued": [],
            "clock": stage_clock,
        }
        routes = routes if routes is not None else self._routes()
        tokens = {
            lifecycle.staging_smoke_token_audience(self.release_id): self.SMOKE_TOKEN,
            self.outputs["staging_api_uri"]: self.API_TOKEN,
            self.outputs["staging_web_uri"]: self.WEB_TOKEN,
        }
        base_http = self.fx.base.FakeHttp

        class RecordingHttp(base_http):
            def request(self, method: str, path: str, **kwargs: Any) -> Any:
                result = super().request(method, path, **kwargs)
                seen["events"].append(self.calls[-1])
                if method == "POST" and path == "/api/v1/jobs":
                    seen["enqueued"].append(kwargs["body"])
                    if result.payload.get("created"):
                        worker_state["queued"] += 1
                return result

        worker_state = self.worker

        def gcloud(argv: Sequence[str], **_kwargs: Any) -> str:
            if argv[0] == "iam":
                return argv[3]
            if list(argv[:3]) == ["run", "jobs", "execute"]:
                seen["events"].append("gcloud " + " ".join(argv))
                if not claims or worker_state["queued"] == 0:
                    # --require-job: an empty queue is a failed execution.
                    raise RuntimeError(f"gcloud run jobs execute {argv[3]} failed with exit status 1")
                if run_worker is not None and run_worker() != 0:
                    raise RuntimeError(f"gcloud run jobs execute {argv[3]} failed with exit status 1")
                worker_state["queued"] -= 1
                worker_state["executions"] += 1
            return ""

        def describe(kind: str, name: str, **_kwargs: Any) -> dict[str, Any]:
            return {"template": {"template": {
                "containers": [{"image": self.outputs["staging_worker_image"]}],
                "vpcAccess": {"egress": "ALL_TRAFFIC"},
            }}}

        def mint(*, audience: str, operator_identity: str, gcloud_bin: str) -> str:
            seen["tokens"].append(audience)
            return tokens[audience]

        def clients(config: Any, *, correlation_id: str) -> Any:
            seen["config"] = config
            return RecordingHttp(routes), None

        def correlation(expected_sha: str, **kwargs: Any) -> str:
            seen["correlation"].append(kwargs)
            return self.fx.base.CORRELATION_ID

        with ExitStack() as stack:
            stack.enter_context(patch.object(lifecycle, "_live_gcloud", side_effect=gcloud))
            stack.enter_context(patch.object(lifecycle, "_live_cloud_run_description", side_effect=describe))
            stack.enter_context(patch.object(lifecycle, "_live_identity_token", side_effect=mint))
            stack.enter_context(patch.object(lifecycle, "_live_gate_clients", side_effect=clients))
            stack.enter_context(patch.object(lifecycle, "_live_gate_correlation_id", side_effect=correlation))
            stack.enter_context(patch.object(lifecycle, "time", stage_clock))
            if poll_interval_seconds is not None:
                stack.enter_context(
                    patch.object(lifecycle, "STAGING_LIVE_E2E_POLL_INTERVAL_SECONDS", poll_interval_seconds)
                )
            if worker_deadline_seconds is not None:
                stack.enter_context(
                    patch.object(lifecycle, "STAGING_LIVE_E2E_WORKER_DEADLINE_SECONDS", worker_deadline_seconds)
                )
            executor = lifecycle.make_live_rehearsal_executor(
                self.outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity=self.outputs["staging_runtime_service_account"],
            )
            result = executor(
                "worker_idempotency",
                {"release_profile": "core-ops", "manifest_digest": self.manifest_digest},
            )
        return result, seen

    def _run_real_api_and_worker_stage(
        self,
        *,
        clock: Any = None,
        after_worker: Callable[[], None] | None = None,
        on_job_readback: Callable[[], None] | None = None,
        worker_deadline_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
    ) -> tuple[Mapping[str, Any], dict[str, Any], list[Any]]:
        import tempfile
        from unittest.mock import patch

        from fastapi.testclient import TestClient

        from apps.api.oday_api.main import create_app
        from apps.worker.oday_worker import handlers
        from product_ops.deployment import cloud_run_job_entrypoint as entry
        from product_ops.deployment.staging_lifecycle import STAGING_SMOKE_ROLES
        from shared.infrastructure.persistence.factory import build_persistence
        from shared.jobs.queue import NonRetryableJobError

        base = self.fx.base
        tenant_id = self.outputs["staging_tenant_id"]
        caller = {
            "x-subject-id": "staging-smoke",
            "x-roles": ",".join(STAGING_SMOKE_ROLES),
            "x-tenant-id": tenant_id,
            "x-correlation-id": base.CORRELATION_ID,
        }

        def refuse(_job: Any, _persistence: Any) -> None:
            raise NonRetryableJobError("external fetch is retired")

        def run_bounded_worker() -> int:
            rc = entry.run_worker(max_jobs=1, require_job=True)
            if after_worker is not None:
                after_worker()
            return rc

        with tempfile.TemporaryDirectory() as directory:
            bundle = build_persistence(mode="sqlite", db_path=Path(directory) / "queue.sqlite")
            try:
                client = TestClient(create_app(persistence=bundle))
                routes = self._routes()

                def serve(method: str, path: str) -> None:
                    def handler(body: Any, headers: Any) -> Any:
                        sent = client.request(
                            method, path, json=body, headers={**caller, **(headers or {})}
                        )
                        if method == "GET" and path.startswith("/api/v1/jobs/") and on_job_readback is not None:
                            on_job_readback()
                        payload = sent.json()
                        if method == "POST" and sent.status_code == 202:
                            serve("GET", f"/api/v1/jobs/{payload['job_id']}")
                        return base.response(sent.status_code, payload)

                    routes[f"{method} {path}"] = handler

                serve("GET", "/api/v1/auth/principal")
                serve("POST", "/api/v1/jobs")
                serve("GET", f"/api/v1/audit/events?correlation_id={base.CORRELATION_ID}")
                with patch.object(handlers, "handle_external_fetch", refuse), \
                        patch.object(entry, "bootstrap_runtime", lambda: bundle):
                    result, seen = self._run_stage(
                        routes,
                        run_worker=run_bounded_worker,
                        clock=clock,
                        worker_deadline_seconds=worker_deadline_seconds,
                        poll_interval_seconds=poll_interval_seconds,
                    )
                jobs = [
                    bundle.job_queue.get(row["job_id"])
                    for row in bundle.engine.query("SELECT job_id FROM durable_jobs")
                ]
            finally:
                bundle.engine.close()

        return result, seen, jobs

    def test_the_stage_enqueues_and_replays_its_probe_before_running_the_worker(self) -> None:
        from product_ops.deployment.staging_lifecycle import staging_smoke_token_audience

        result, seen = self._run_stage()

        self.assertTrue(result["success"], result.get("detail"))
        proof = result["worker_idempotency"]
        self.assertTrue(proof["ok"])
        self.assertEqual(
            (proof["terminal_status"], proof["expected_terminal_status"]), ("succeeded", "succeeded")
        )
        self.assertTrue({
            "worker:enqueue",
            "worker:idempotent_replay",
            "worker:drain_trigger",
            "worker:terminal_success",
            "audit:durable_receipt",
            "audit:idempotent_replay_receipt",
        } <= {check["name"] for check in proof["checks"]})
        events = seen["events"]
        executes = [i for i, event in enumerate(events) if event.startswith("gcloud run jobs execute")]
        enqueues = [i for i, event in enumerate(events) if event == "POST /api/v1/jobs"]
        self.assertEqual(len(executes), 1, events)
        self.assertEqual(len(enqueues), 2, events)
        self.assertLess(max(enqueues), executes[0])
        self.assertIn(f"GET /api/v1/jobs/{self.fx.base.JOB_ID}", events[executes[0]:])
        # The worker job keeps its Terraform args (--max-jobs 1 --require-job).
        self.assertNotIn("--args", events[executes[0]])
        self.assertIn(self.outputs["staging_worker_job_name"], events[executes[0]])
        self.assertEqual(self.worker, {"queued": 0, "executions": 1})
        # The probe is the gate's store-ops-materialize job for the release
        # tenant (the scheduler's own next job), never an external-fetch, with
        # the smoke principal and API transport token of the release.
        self.assertEqual(
            [(body["job_type"], body["payload"]) for body in seen["enqueued"]],
            [("store-ops-materialize", {"tenant_id": self.outputs["staging_tenant_id"]})] * 2,
        )
        config = seen["config"]
        self.assertEqual((config.external_provider_mode, config.required_provider_ids), ("disabled", ()))
        self.assertEqual((config.bearer_token, config.api_transport_token), (self.SMOKE_TOKEN, self.API_TOKEN))
        self.assertEqual(
            sorted(set(seen["tokens"])),
            sorted([staging_smoke_token_audience(self.release_id), self.outputs["staging_api_uri"]]),
        )
        self.assertEqual(seen["correlation"], [{"purpose": "worker-idempotency"}])

    def test_the_stage_passes_on_the_real_api_and_worker_with_external_fetch_retired(self) -> None:
        """ODP-LEGACY-EXTERNAL-CUTOVER-RETIRE-261221-DEV: no legacy producer needed.

        The release API, durable queue and worker entrypoint (``--max-jobs 1
        --require-job``) are real; only ``handle_external_fetch`` is replaced by
        one that refuses every job, as it will after the producer is removed.
        """
        from product_ops.deployment import staging_lifecycle as lifecycle

        tenant_id = self.outputs["staging_tenant_id"]
        result, seen, jobs = self._run_real_api_and_worker_stage()

        self.assertTrue(result["success"], result.get("detail"))
        proof = result["worker_idempotency"]
        self.assertTrue(proof["ok"])
        self.assertEqual(
            (proof["terminal_status"], proof["expected_terminal_status"]), ("succeeded", "succeeded")
        )
        self.assertTrue({
            "worker:enqueue",
            "worker:idempotent_replay",
            "worker:drain_trigger",
            "worker:terminal_success",
            "audit:durable_receipt",
            "audit:idempotent_replay_receipt",
        } <= {check["name"] for check in proof["checks"] if check["ok"]})
        self.assertEqual(
            [(job.job_type, job.payload, job.status.value, job.attempts) for job in jobs],
            [("store-ops-materialize", {"tenant_id": tenant_id}, "succeeded", 1)],
        )
        events = seen["events"]
        executes = [i for i, event in enumerate(events) if event.startswith("gcloud run jobs execute")]
        self.assertEqual(len(executes), 1, events)
        self.assertIn(f"GET /api/v1/jobs/{jobs[0].job_id}", events[executes[0] + 1:])
        config = seen["config"]
        self.assertEqual(config.worker_deadline_seconds, lifecycle.STAGING_LIVE_E2E_WORKER_DEADLINE_SECONDS)
        self.assertEqual((config.external_provider_mode, config.required_provider_ids), ("disabled", ()))

    def test_slow_valid_worker_completion_and_readback_still_passes_within_deadline(self) -> None:
        from product_ops.deployment import staging_lifecycle as lifecycle

        tenant_id = self.outputs["staging_tenant_id"]
        clock = self.fx.base.FakeClock()

        def advance_worker() -> None:
            clock.value += 120.0

        def advance_readback() -> None:
            clock.value += 5.0

        result, seen, jobs = self._run_real_api_and_worker_stage(
            clock=clock,
            after_worker=advance_worker,
            on_job_readback=advance_readback,
        )

        self.assertTrue(result["success"], result.get("detail"))
        proof = result["worker_idempotency"]
        self.assertTrue(proof["ok"])
        self.assertEqual(
            (proof["terminal_status"], proof["expected_terminal_status"]), ("succeeded", "succeeded")
        )
        self.assertEqual(clock.value, 125.0)
        self.assertEqual(
            [(job.job_type, job.payload, job.status.value, job.attempts) for job in jobs],
            [("store-ops-materialize", {"tenant_id": tenant_id}, "succeeded", 1)],
        )
        events = seen["events"]
        executes = [i for i, event in enumerate(events) if event.startswith("gcloud run jobs execute")]
        self.assertEqual(len(executes), 1, events)
        self.assertIn(f"GET /api/v1/jobs/{jobs[0].job_id}", events[executes[0] + 1:])
        self.assertTrue({
            "audit:durable_receipt",
            "audit:idempotent_replay_receipt",
        } <= {check["name"] for check in proof["checks"] if check["ok"]})
        config = seen["config"]
        self.assertEqual(config.worker_deadline_seconds, lifecycle.STAGING_LIVE_E2E_WORKER_DEADLINE_SECONDS)
        self.assertEqual((config.external_provider_mode, config.required_provider_ids), ("disabled", ()))

    def test_delayed_terminal_transition_passes_before_deadline(self) -> None:
        from product_ops.deployment import staging_lifecycle as lifecycle

        base = self.fx.base
        polls = {"count": 0}

        def delayed_readback(_body: Any, _headers: Any) -> Any:
            polls["count"] += 1
            status = "succeeded" if polls["count"] >= 3 else "running"
            return base.terminal_job(
                base.JOB_ID,
                status=status,
                attempts=self.worker["executions"],
                tenant_id=self.outputs["staging_tenant_id"],
            )

        result, seen = self._run_stage(
            self._routes(**{f"GET /api/v1/jobs/{base.JOB_ID}": delayed_readback}),
        )

        self.assertTrue(result["success"], result.get("detail"))
        self.assertEqual(result["worker_idempotency"]["terminal_status"], "succeeded")
        events = seen["events"]
        executes = [i for i, event in enumerate(events) if event.startswith("gcloud run jobs execute")]
        self.assertEqual(len(executes), 1, events)
        readbacks = [
            event for event in events[executes[0] + 1:] if event == f"GET /api/v1/jobs/{base.JOB_ID}"
        ]
        self.assertEqual(len(readbacks), 3)
        self.assertEqual(seen["clock"].value, 2 * lifecycle.STAGING_LIVE_E2E_POLL_INTERVAL_SECONDS)

    def test_a_job_that_never_reaches_terminal_state_fails_at_deadline(self) -> None:
        from product_ops.deployment import staging_lifecycle as lifecycle

        base = self.fx.base
        result, seen = self._run_stage(self._routes(processed_status="running"))

        self.assertFalse(result["success"])
        proof = result["worker_idempotency"]
        checks = {check["name"]: check["ok"] for check in proof["checks"]}
        self.assertTrue(checks["worker:drain_trigger"])
        failed = {name for name, ok in checks.items() if not ok}
        self.assertEqual(failed, {"worker:terminal_success"})
        self.assertEqual(proof["terminal_status"], "running")
        self.assertIn("status=running", result["detail"])
        self.assertIn(f"deadline={lifecycle.STAGING_LIVE_E2E_WORKER_DEADLINE_SECONDS}s", result["detail"])
        readbacks = [event for event in seen["events"] if event == f"GET /api/v1/jobs/{base.JOB_ID}"]
        self.assertGreater(len(readbacks), 1)
        self.assertEqual(seen["clock"].value, lifecycle.STAGING_LIVE_E2E_WORKER_DEADLINE_SECONDS)

    def test_true_timeout_during_drain_or_readback_fails_without_false_pass(self) -> None:
        from product_ops.deployment import staging_lifecycle as lifecycle

        base = self.fx.base
        deadline = lifecycle.STAGING_LIVE_E2E_WORKER_DEADLINE_SECONDS

        with self.subTest(phase="drain_exhausts_deadline"):
            self.worker = {"queued": 0, "executions": 0}
            clock = base.FakeClock()

            def exhaust_during_drain() -> int:
                clock.value += deadline
                return 0

            result, seen = self._run_stage(clock=clock, run_worker=exhaust_during_drain)
            self.assertFalse(result["success"])
            proof = result["worker_idempotency"]
            checks = {check["name"]: check["ok"] for check in proof["checks"]}
            self.assertTrue(checks["worker:drain_trigger"])
            self.assertEqual({name for name, ok in checks.items() if not ok}, {"worker:terminal_success"})
            self.assertEqual(proof["terminal_status"], "unverified")
            self.assertIn("no job readback before deadline", result["detail"])
            readbacks = [event for event in seen["events"] if event == f"GET /api/v1/jobs/{base.JOB_ID}"]
            self.assertEqual(len(readbacks), 0)

        with self.subTest(phase="readback_exhausts_deadline"):
            self.worker = {"queued": 0, "executions": 0}
            clock = base.FakeClock()

            def slow_drain() -> int:
                clock.value += 100.0
                return 0

            def exhaust_during_readback(_body: Any, _headers: Any) -> Any:
                clock.value += deadline - 100.0
                return base.terminal_job(
                    base.JOB_ID,
                    status="succeeded",
                    attempts=self.worker["executions"],
                    tenant_id=self.outputs["staging_tenant_id"],
                )

            result, seen = self._run_stage(
                self._routes(**{f"GET /api/v1/jobs/{base.JOB_ID}": exhaust_during_readback}),
                clock=clock,
                run_worker=slow_drain,
            )
            self.assertFalse(result["success"])
            proof = result["worker_idempotency"]
            checks = {check["name"]: check["ok"] for check in proof["checks"]}
            self.assertTrue(checks["worker:drain_trigger"])
            self.assertEqual({name for name, ok in checks.items() if not ok}, {"worker:terminal_success"})
            self.assertEqual(proof["terminal_status"], "unverified")
            self.assertIn("no job readback before deadline", result["detail"])
            readbacks = [event for event in seen["events"] if event == f"GET /api/v1/jobs/{base.JOB_ID}"]
            self.assertEqual(len(readbacks), 1)

    def test_a_credential_bound_to_another_tenant_is_never_enqueued(self) -> None:
        for tenant_id in ("another-tenant", None):
            with self.subTest(tenant_id=tenant_id):
                result, seen = self._run_stage(self._routes(**{
                    "GET /api/v1/auth/principal": self.fx.base.principal_response(tenant_id),
                }))

                self.assertFalse(result["success"])
                self.assertIn("worker:probe_tenant", result["detail"])
                self.assertEqual(seen["enqueued"], [])
                self.assertFalse(any(event.startswith("gcloud") for event in seen["events"]))

    def test_a_replay_that_creates_a_new_job_fails_the_stage(self) -> None:
        base = self.fx.base

        def always_new(_body: Any, _headers: Any) -> Any:
            return base.response(202, base.enqueue_payload(
                created=True, tenant_id=self.outputs["staging_tenant_id"],
            ))

        result, _ = self._run_stage(self._routes(**{"POST /api/v1/jobs": always_new}))

        self.assertFalse(result["success"])
        self.assertIn("worker:idempotent_replay", result["detail"])
        self.assertIn("created=True", result["detail"])

    def test_a_worker_that_claims_nothing_fails_the_stage(self) -> None:
        result, seen = self._run_stage(claims=False)

        self.assertFalse(result["success"])
        failed = {check["name"] for check in result["worker_idempotency"]["checks"] if not check["ok"]}
        self.assertEqual(failed, {"worker:drain_trigger", "worker:terminal_success"})
        self.assertIn("worker job execution failed", result["detail"])
        self.assertIn("status=queued", result["detail"])
        self.assertEqual(result["worker_idempotency"]["terminal_status"], "queued")

    def test_an_unexpected_terminal_state_fails_the_stage(self) -> None:
        result, _ = self._run_stage(self._routes(processed_status="failed"))

        self.assertFalse(result["success"])
        self.assertIn("worker:terminal_success", result["detail"])
        self.assertIn("status=failed", result["detail"])

    def test_a_runtime_not_confirming_disabled_providers_is_never_enqueued(self) -> None:
        readiness = self.fx.missing_model_readiness("core-ops")
        readiness["details"]["provider"]["mode"] = "live"
        result, seen = self._run_stage(self._routes(**{
            "anon GET /readiness": self.fx.base.response(200, readiness),
        }))

        self.assertFalse(result["success"])
        self.assertIn("worker:provider_mode_alignment", result["detail"])
        self.assertNotIn("POST /api/v1/jobs", seen["events"])
        self.assertFalse(any(event.startswith("gcloud") for event in seen["events"]))

    def test_tokens_never_reach_the_stage_result(self) -> None:
        base = self.fx.base
        echo = {"detail": f"Bearer {self.SMOKE_TOKEN} {self.API_TOKEN}"}
        result, _ = self._run_stage(self._routes(**{"POST /api/v1/jobs": base.response(500, echo)}))

        self.assertFalse(result["success"])
        self.assertIn("worker:enqueue", result["detail"])
        for secret in (self.SMOKE_TOKEN, self.API_TOKEN, self.WEB_TOKEN):
            self.assertNotIn(secret, json.dumps(result))

    def test_the_stage_proof_reaches_the_verify_receipt(self) -> None:
        stage_result, _ = self._run_stage()

        from product_ops.deployment.staging_lifecycle import verify_ephemeral_staging

        receipt = verify_ephemeral_staging(
            release_id=self.release_id,
            candidate_sha=self.candidate_sha,
            manifest_digest=self.manifest_digest,
            project_id=self.project_id,
            dry_run=True,
            stage_executor=lambda stage, _c: stage_result if stage == "worker_idempotency" else True,
            now=self.now,
        )
        stage = next(r for r in receipt.resources if r["stage"] == "worker_idempotency")
        self.assertTrue(stage["proof"]["worker_idempotency"]["ok"])


def dataclasses_replace(obj: StagingConfig, **changes: Any) -> StagingConfig:
    d = obj.to_dict()
    d.update(changes)
    return StagingConfig(**d)



class StagingPasswordLoginRuntimeWiringTests(unittest.TestCase):
    """ODP-STAGING-PASSWORD-RUNTIME-WIRING-261114.

    The ephemeral release wires the existing Web password -> durable
    identity/session/throttle -> local JWT -> API AuthenticationBoundary chain
    from release-owned resources only. Every key, account and token below is a
    SYNTHETIC fixture: these tests prove the configuration reaches the same
    verifier and is refused when wrong. They are not a live sign-in, a real
    account, or any UAT case.
    """

    SYNTHETIC_IDENTITY_KEY = "SYNTHETICidentitysigningkeyFORTESTSONLY0000000000000000000000000"
    SYNTHETIC_DATABASE_URL = "postgresql://synthetic:synthetic@/synthetic?host=/cloudsql/synthetic"
    #: Expected local JWT contract, written out here rather than imported: the
    #: only runtime owner is the module's main.tf locals, which these pin.
    LOCAL_ISSUER = "urn:odp:identity:local"
    LOCAL_AUDIENCE_PREFIX = "urn:odp:staging-identity:"

    def setUp(self) -> None:
        self.release_id = "odp-20260824-001"
        self.main_text = (MODULE_DIR / "main.tf").read_text(encoding="utf-8")

    def _local_audience(self, release_id: str | None = None) -> str:
        return self.LOCAL_AUDIENCE_PREFIX + release_label_value(release_id or self.release_id)

    def _config(self, release_id: str | None = None) -> StagingConfig:
        return StagingConfig(
            release_id=release_id or self.release_id,
            candidate_sha="a" * 40,
            manifest_digest="sha256:" + "b" * 64,
            project_id="oday-staging-proj",
            owner_task_id="ODP-STAGING-PASSWORD-RUNTIME-WIRING-261114",
            kms_key_id="projects/oday-staging-proj/locations/asia-east1/keyRings/staging/cryptoKeys/release",
            deployer_service_account_email="deployer@oday-staging-proj.iam.gserviceaccount.com",
            created_at="2026-08-27T06:00:00Z",
        )

    def _service_block(self, name: str) -> str:
        start = self.main_text.index(f'resource "google_cloud_run_v2_service" "{name}"')
        end = self.main_text.index("\nresource ", start + 1)
        return self.main_text[start:end]

    def _rendered_env(self, service: str, release_id: str | None = None) -> dict[str, str]:
        """Render the static env of one service for a release, with synthetic secrets.

        Module variables come from the tfvars the lifecycle caller writes.
        """

        from product_ops.deployment.staging_lifecycle import (
            generate_tfvars,
            staging_smoke_token_audience,
        )

        release = release_id or self.release_id
        tfvars = generate_tfvars(self._config(release))
        locals_ = {
            "local.local_identity_issuer": self.LOCAL_ISSUER,
            "local.local_identity_audience": self._local_audience(release),
            "local.smoke_token_audience": staging_smoke_token_audience(release),
            "var.web_base_url": tfvars["web_base_url"],
        }
        secrets = {
            "staging_identity_token_signing_key": self.SYNTHETIC_IDENTITY_KEY,
            "staging_database_url": self.SYNTHETIC_DATABASE_URL,
            "staging_cursor_signing_key": "SYNTHETIC-cursor-key",
            "staging_web_session": "SYNTHETIC-web-session-secret",
        }
        env: dict[str, str] = {}
        block = self._service_block(service)
        for name, literal, expression in re.findall(
            r'env \{\n\s*name\s*=\s*"([A-Z0-9_]+)"\n\s*value\s*=\s*(?:"([^"]*)"|(\S+))\n', block
        ):
            if literal or expression == "":
                env[name] = literal
            elif expression in locals_:
                env[name] = locals_[expression]
        for name, secret in re.findall(
            r'env \{\n\s*name = "([A-Z0-9_]+)"\n\s*value_source \{\n\s*secret_key_ref \{\n'
            r"\s*secret\s*= google_secret_manager_secret\.(\w+)\.secret_id",
            block,
        ):
            env[name] = secrets[secret]
        return env

    def _boundary(self, env: Mapping[str, str], identity_store: Any = None, session_service: Any = None):
        from modules.opsboard.auth import AuthenticationBoundary
        from modules.opsboard.auth.config import config_from_env

        config = config_from_env(env, identity_store=identity_store, session_service=session_service)
        return config, AuthenticationBoundary(config)

    def _local_token(
        self,
        *,
        key: str | None = None,
        kid: str = "local-default",
        audience: str | None = None,
        issuer: str = "urn:odp:identity:local",
        sub: str | None = None,
        sid: str | None = None,
        tenant_id: str | None = None,
    ) -> str:
        """The claim shape apps/web/src/lib/auth/localJwt.ts mintLocalJwt signs."""

        import time
        from uuid import uuid4

        from modules.opsboard.auth.jwt import SigningKey, encode_compact_jwt

        now = int(time.time())
        claims = {
            "iss": issuer,
            "aud": audience or self._local_audience(),
            "sub": sub or str(uuid4()),
            "sid": sid or str(uuid4()),
            "tenant_id": tenant_id or str(uuid4()),
            "iat": now,
            "exp": now + 120,
        }
        signing = SigningKey(
            kid=kid, algorithm="HS256", secret=(key or self.SYNTHETIC_IDENTITY_KEY).encode("utf-8")
        )
        return encode_compact_jwt(claims, signing)

    def test_terraform_local_identity_contract_is_release_bound_and_distinct(self) -> None:
        from product_ops.deployment import staging_lifecycle
        from product_ops.deployment.staging_lifecycle import (
            STAGING_SMOKE_TOKEN_AUDIENCE_PREFIX,
            staging_smoke_token_audience,
        )

        issuer = re.search(r'local_identity_issuer\s*=\s*"([^"]+)"', self.main_text)
        audience = re.search(r'local_identity_audience\s*=\s*"([^"]+)"', self.main_text)
        self.assertIsNotNone(issuer)
        self.assertIsNotNone(audience)
        self.assertEqual(issuer.group(1), self.LOCAL_ISSUER)
        # Same local issuer as the root stack and the Web signer.
        self.assertRegex(
            (ROOT / "infra/terraform/main.tf").read_text(encoding="utf-8"),
            rf'ODP_AUTH_LOCAL_ISSUER\s*=\s*"{re.escape(self.LOCAL_ISSUER)}"',
        )
        self.assertEqual(audience.group(1), self.LOCAL_AUDIENCE_PREFIX + "${local.release_label}")
        self.assertNotEqual(self.LOCAL_AUDIENCE_PREFIX, STAGING_SMOKE_TOKEN_AUDIENCE_PREFIX)
        self.assertNotEqual(self._local_audience(), staging_smoke_token_audience(self.release_id))
        # main.tf is the only owner: the lifecycle module carries no parallel
        # local identity rule that production code never calls.
        for name in dir(staging_lifecycle):
            self.assertNotIn("LOCAL_IDENTITY", name.upper(), name)
        # Alphanumeric key: config_from_env reads a key without ':' as the
        # single kid "local-default" that the Web signer stamps.
        key_block = re.search(
            r'resource "random_password" "staging_identity_token_signing_key" \{\n(.*?)\n\}', self.main_text, re.S
        )
        self.assertIsNotNone(key_block)
        self.assertIn("special = false", key_block.group(1))
        self.assertIn("length  = 64", key_block.group(1))

    def test_web_and_api_render_the_same_local_jwt_contract(self) -> None:
        api = self._rendered_env("staging_api")
        web = self._rendered_env("staging_web")
        for name in ("ODP_AUTH_MODE", "ODP_AUTH_LOCAL_ISSUER", "ODP_AUTH_LOCAL_AUDIENCES",
                     "ODP_IDENTITY_TOKEN_SIGNING_KEY", "ODAY_DATABASE_URL"):
            self.assertIn(name, api, name)
            self.assertEqual(api[name], web.get(name), name)
        self.assertEqual(api["ODP_AUTH_MODE"], "local")
        self.assertEqual(web["ODP_PRODUCT_MODE"], "production")
        self.assertEqual(web["ODP_WEB_ALLOW_LEGACY_TRUSTED_HEADERS"], "false")
        # Session seal, signer and cursor key stay distinct.
        self.assertNotEqual(web["ODP_WEB_SESSION_SECRET"], web["ODP_IDENTITY_TOKEN_SIGNING_KEY"])
        self.assertNotIn("ODP_WEB_SESSION_SECRET", api)
        self.assertNotIn("ODP_INTAKE_CURSOR_SIGNING_KEY", web)
        self.assertNotIn("ODP_AUTH_PRINCIPAL_MAP", web)
        for name in web:
            self.assertFalse(name.startswith(("ODP_WEB_OIDC", "ODP_AUTH_OIDC")), name)
        for name in api:
            self.assertFalse(name.startswith("ODP_AUTH_OIDC"), name)

    def test_release_api_env_reaches_the_same_auth_boundary_and_refuses_wrong_tokens(self) -> None:
        from modules.opsboard.auth import AuthFailureReason, Credentials
        from product_ops.deployment.staging_lifecycle import staging_smoke_token_audience

        config, boundary = self._boundary(self._rendered_env("staging_api"))
        self.assertTrue(config.is_configured)
        self.assertEqual(config.local_issuer, "urn:odp:identity:local")
        self.assertEqual(set(config.local_signing_keys), {"local-default"})
        self.assertEqual(config.local_audiences, frozenset({self._local_audience()}))
        # The smoke service path is unchanged: Google issuer, smoke audience only.
        self.assertEqual(config.service_issuer, "https://accounts.google.com")
        self.assertEqual(config.service_audiences, frozenset({staging_smoke_token_audience(self.release_id)}))
        self.assertFalse(config.oidc_enabled)

        def reason(token: str) -> Any:
            outcome = boundary.authenticate(Credentials(bearer_token=token))
            self.assertFalse(outcome.authenticated)
            return outcome.reason

        # A correctly signed release token passes signature/issuer/audience and
        # still needs the authoritative durable session: no store, no trust.
        self.assertEqual(reason(self._local_token()), AuthFailureReason.BOUNDARY_NOT_CONFIGURED)
        self.assertEqual(reason(self._local_token(key="SYNTHETICotherreleasekey" * 3)), AuthFailureReason.BAD_SIGNATURE)
        self.assertEqual(reason(self._local_token(kid="dev-cohort")), AuthFailureReason.UNKNOWN_KEY)
        self.assertEqual(
            reason(self._local_token(audience=staging_smoke_token_audience(self.release_id))),
            AuthFailureReason.AUDIENCE_MISMATCH,
        )
        self.assertEqual(
            reason(self._local_token(audience=self._local_audience("odp-20260824-002"))),
            AuthFailureReason.AUDIENCE_MISMATCH,
        )
        self.assertEqual(reason(self._local_token(issuer="urn:odp:identity:dev")), AuthFailureReason.ISSUER_MISMATCH)

    def test_another_release_key_or_missing_key_is_refused(self) -> None:
        from modules.opsboard.auth import AuthFailureReason, Credentials

        env = self._rendered_env("staging_api")
        # A token signed for a different release (its own key and audience).
        _, boundary = self._boundary(env)
        other = self._local_token(key="SYNTHETICanotherreleasekey" * 3)
        self.assertEqual(
            boundary.authenticate(Credentials(bearer_token=other)).reason, AuthFailureReason.BAD_SIGNATURE
        )
        # Missing signing key: local tokens never verify.
        missing = dict(env)
        missing.pop("ODP_IDENTITY_TOKEN_SIGNING_KEY")
        config, boundary = self._boundary(missing)
        self.assertEqual(config.local_signing_keys, {})
        self.assertFalse(boundary.authenticate(Credentials(bearer_token=self._local_token())).authenticated)
        # Missing local audience: no audience is accepted for local tokens.
        no_audience = dict(env)
        no_audience.pop("ODP_AUTH_LOCAL_AUDIENCES")
        _, boundary = self._boundary(no_audience)
        self.assertEqual(
            boundary.authenticate(Credentials(bearer_token=self._local_token())).reason,
            AuthFailureReason.AUDIENCE_MISMATCH,
        )

    def test_durable_account_row_not_token_claims_decides_tenant_and_roles(self) -> None:
        """SYNTHETIC in-memory stores: exercises the boundary decision only."""

        from uuid import uuid4

        from modules.opsboard.auth import AuthFailureReason, Credentials
        from shared.auth import Role
        from shared.identity import (
            Account,
            InMemoryIdentityStore,
            InMemorySessionRepository,
            SessionConfig,
            SessionService,
        )

        identity_store = InMemoryIdentityStore()
        session_service = SessionService(repository=InMemorySessionRepository(), config=SessionConfig())
        _, boundary = self._boundary(
            self._rendered_env("staging_api"), identity_store=identity_store, session_service=session_service
        )
        account_id, tenant_id = uuid4(), uuid4()
        identity_store.save_account(
            Account(
                account_id=account_id,
                tenant_id=tenant_id,
                username="synthetic_staging_user",
                email="synthetic-staging-user@example.invalid",
                status="active",
            )
        )
        session = session_service.create_session(account_id=account_id, provider="local_password")

        # Wrong tenant claim: the account row wins and the token is refused.
        wrong_tenant = self._local_token(sub=str(account_id), sid=str(session.session_id), tenant_id=str(uuid4()))
        self.assertEqual(
            boundary.authenticate(Credentials(bearer_token=wrong_tenant)).reason, AuthFailureReason.TENANT_MISMATCH
        )
        # A session of another account is refused.
        other_session = session_service.create_session(account_id=uuid4(), provider="local_password")
        stolen = self._local_token(sub=str(account_id), sid=str(other_session.session_id), tenant_id=str(tenant_id))
        self.assertFalse(boundary.authenticate(Credentials(bearer_token=stolen)).authenticated)

        # Matching token: roles come from the durable store only (none granted).
        token = self._local_token(sub=str(account_id), sid=str(session.session_id), tenant_id=str(tenant_id))
        outcome = boundary.authenticate(Credentials(bearer_token=token))
        self.assertTrue(outcome.authenticated)
        self.assertEqual(outcome.principal.attributes["provider"], "local_password")
        self.assertEqual(set(outcome.principal.roles), set())
        identity_store.set_account_roles(account_id, [Role.OPERATIONS_MANAGER])
        outcome = boundary.authenticate(Credentials(bearer_token=token))
        self.assertEqual(set(outcome.principal.roles), {Role.OPERATIONS_MANAGER})

    def test_identity_signing_key_secret_is_release_inventory_with_cleanup_labels(self) -> None:
        cfg = self._config()
        names = get_ephemeral_resource_names(self.release_id, cfg.project_id)
        self.assertEqual(names["secret_identity_key"], f"{names['name_prefix']}-identity-signing-key")
        planned = plan_staging_resources(cfg, now=datetime(2026, 8, 27, 7, 0, 0, tzinfo=UTC))
        secrets = [r for r in planned if r.resource_type == "google_secret_manager_secret"]
        self.assertEqual(
            [r.resource_name for r in secrets],
            [names["secret_db_url"], names["secret_cursor_key"], names["secret_web_session"],
             names["secret_identity_key"], names["secret_admin_initial"], names["secret_admin_sign_in"]],
        )
        key = secrets[3]
        self.assertEqual(key.resource_id, f"projects/{cfg.project_id}/secrets/{names['secret_identity_key']}")
        self.assertTrue(is_staging_ephemeral_resource(key.labels, self.release_id))
        self.assertEqual(key.expires_at, secrets[0].expires_at)
        # Terraform labels the secret with the same release labels used for cleanup.
        secret_block = re.search(
            r'resource "google_secret_manager_secret" "staging_identity_token_signing_key" \{\n(.*?)\n\}',
            self.main_text,
            re.S,
        )
        self.assertIsNotNone(secret_block)
        self.assertIn("labels = local.resource_labels", secret_block.group(1))
        # Never a module output.
        outputs_text = (MODULE_DIR / "outputs.tf").read_text(encoding="utf-8")
        self.assertNotIn("identity", outputs_text)
        self.assertNotIn("signing", outputs_text)

    def test_web_is_configured_with_the_governed_console_origin(self) -> None:
        """caller config -> tfvars -> module variable -> Web ODP_WEB_BASE_URL.

        The required staging console host must be the Web's configured origin:
        the Web derives no alias for a custom domain, so a run.app origin would
        send the post-login redirect off the host that received the host-only
        session cookie. The app's Host/CSRF/cookie rules are not changed here.
        """

        from urllib.parse import urlsplit

        from product_ops.deployment.staging_lifecycle import (
            STAGING_WEB_PUBLIC_ORIGIN,
            generate_tfvars,
        )

        self.assertEqual(STAGING_WEB_PUBLIC_ORIGIN, "https://console-staging.oday-plus.com.tw")
        for release in (self.release_id, "odp-20260824-002"):
            tfvars = generate_tfvars(self._config(release))
            self.assertEqual(tfvars["web_base_url"], STAGING_WEB_PUBLIC_ORIGIN)
            self.assertEqual(self._rendered_env("staging_web", release)["ODP_WEB_BASE_URL"], STAGING_WEB_PUBLIC_ORIGIN)
            self.assertNotIn("project_number", tfvars)
        parsed = urlsplit(STAGING_WEB_PUBLIC_ORIGIN)
        self.assertEqual((parsed.scheme, parsed.path, parsed.query, parsed.port), ("https", "", "", None))
        self.assertFalse(parsed.hostname.endswith(".run.app"))
        # The API never receives the Web origin, and the Web reads it only
        # from the module variable (no locally derived Cloud Run URL).
        self.assertNotIn("ODP_WEB_BASE_URL", self._rendered_env("staging_api"))
        self.assertRegex(
            self._service_block("staging_web"), r'name\s*=\s*"ODP_WEB_BASE_URL"\n\s*value\s*=\s*var\.web_base_url\n'
        )
        self.assertNotIn("run.app", re.sub(r"#.*", "", self.main_text))
        self.assertNotIn("project_number", self.main_text)

    def test_workflow_passes_no_origin_override_and_no_shared_identity_secret_to_staging(self) -> None:
        import yaml

        workflow = yaml.safe_load((ROOT / ".github/workflows/deploy-dev.yml").read_text(encoding="utf-8"))
        steps = workflow["jobs"]["deploy"]["steps"]
        create = next(s for s in steps if "staging_lifecycle.py create" in str(s.get("run", "")))
        run = str(create["run"])
        # The governed origin is fixed by the lifecycle; the run cannot swap in
        # the job's environment ODP_WEB_BASE_URL, a run.app URL or a number.
        for override in ("--project-number", "--web-base-url", "projectNumber", "ODP_WEB_BASE_URL"):
            self.assertNotIn(override, run)
        # The release creates its own key; the shared dev/prod key and session
        # secret references never reach the staging lifecycle.
        staging_runs = "\n".join(
            str(s.get("run", "")) for s in steps if "staging_lifecycle.py" in str(s.get("run", ""))
        )
        for forbidden in (
            "ODP_IDENTITY_TOKEN_SIGNING_KEY",
            "ODP_WEB_SESSION_SECRET",
            "ODP_DEV_ADMIN",
            "ODP_OPERATOR_SMOKE",
            "ODP_IDENTITY_BOOTSTRAP",
        ):
            self.assertNotIn(forbidden, staging_runs)
            self.assertNotIn(forbidden, str(create.get("env", "")))


class StagingIdentityTokenMintingTests(unittest.TestCase):
    """The deployer mints release ID tokens via IAM generateIdToken, not gcloud impersonation."""

    SA = "stg-odp-60cf78695-d1182418-rt@odayplus-runtime-20260825.iam.gserviceaccount.com"

    def _mint(self, *, access_token: str = "deployer-access", response: Any = None, error: Exception | None = None):
        import io
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        captured: dict[str, Any] = {}

        class _Response(io.BytesIO):
            def __enter__(self) -> _Response:
                return self

            def __exit__(self, *_exc: Any) -> None:
                self.close()

        def urlopen(request: Any, timeout: float) -> Any:
            captured["request"] = request
            captured["timeout"] = timeout
            if error is not None:
                raise error
            return _Response(json.dumps(response).encode("utf-8"))

        with patch.object(lifecycle, "_live_gcloud", return_value=access_token) as cloud, patch.object(
            lifecycle.urllib.request, "urlopen", side_effect=urlopen
        ):
            try:
                token = lifecycle._live_identity_token(audience="https://api.example.test", operator_identity=self.SA)
            except RuntimeError as exc:
                token = exc
        return token, cloud, captured

    def test_mints_with_the_deployer_token_and_never_impersonates(self) -> None:
        token, cloud, captured = self._mint(response={"token": "id-token-value"})
        self.assertEqual(token, "id-token-value")
        # Only the deployer's own access token is read; no gcloud impersonation,
        # which would call generateAccessToken and need serviceAccountTokenCreator.
        self.assertEqual([call.args[0] for call in cloud.call_args_list], [["auth", "print-access-token"]])
        request = captured["request"]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(
            request.full_url,
            f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{self.SA}:generateIdToken",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer deployer-access")
        self.assertEqual(
            json.loads(request.data.decode("utf-8")),
            {"audience": "https://api.example.test", "includeEmail": True},
        )

    def test_http_refusal_fails_closed_without_leaking_tokens(self) -> None:
        import urllib.error

        token, _cloud, _captured = self._mint(
            error=urllib.error.HTTPError("https://iamcredentials.example", 403, "Forbidden", {}, None)
        )
        self.assertIsInstance(token, RuntimeError)
        self.assertIn("HTTP 403", str(token))
        self.assertNotIn("deployer-access", str(token))
        self.assertIsNone(token.__cause__)

    def test_empty_access_token_or_empty_id_token_fails_closed(self) -> None:
        token, _cloud, captured = self._mint(access_token="")
        self.assertIsInstance(token, RuntimeError)
        self.assertNotIn("request", captured)
        for response in ({}, {"token": "  "}, ["not", "an", "object"]):
            token, _cloud, _captured = self._mint(response=response)
            self.assertIsInstance(token, RuntimeError, response)
            self.assertIn("empty output", str(token))



class StagingCloudRunV2AdminApiTests(unittest.TestCase):
    """The native Cloud Run Admin API v2 boundary used by the rollback rehearsal."""

    TOKEN = "ya29.deployer-secret-access-token"
    SERVICE = "stg-odp-20260824-001-1a2b3c4d-api"
    BASE = "https://run.googleapis.com/v2/projects/oday-staging-proj/locations/asia-east1/services"

    def _call(self, *, method: str = "GET", body: Any = None, response: Any = None, error: Exception | None = None):
        import io
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        captured: dict[str, Any] = {}

        class _Response(io.BytesIO):
            def __enter__(self) -> _Response:
                return self

            def __exit__(self, *_exc: Any) -> None:
                self.close()

        def urlopen(request: Any, timeout: float) -> Any:
            captured["request"] = request
            if error is not None:
                raise error
            return _Response(json.dumps(response).encode("utf-8"))

        with patch.object(lifecycle.urllib.request, "urlopen", side_effect=urlopen):
            try:
                result = lifecycle._live_cloud_run_v2_request(
                    method, f"{self.BASE}/{self.SERVICE}?updateMask=traffic", self.TOKEN, body=body
                )
            except RuntimeError as exc:
                result = exc
        return result, captured

    def _assert_no_token(self, exc: BaseException) -> None:
        import traceback

        self.assertNotIn(self.TOKEN, str(exc))
        self.assertIsNone(exc.__cause__)
        self.assertTrue(exc.__suppress_context__)
        self.assertNotIn(self.TOKEN, "".join(traceback.format_exception(exc)))

    def test_patch_sends_the_deployer_token_and_json_body(self) -> None:
        result, captured = self._call(method="PATCH", body={"traffic": []}, response={"name": "op"})
        self.assertEqual(result, {"name": "op"})
        request = captured["request"]
        self.assertEqual(request.get_method(), "PATCH")
        self.assertEqual(request.full_url, f"{self.BASE}/{self.SERVICE}?updateMask=traffic")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {self.TOKEN}")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data.decode("utf-8")), {"traffic": []})

    def test_failures_fail_closed_without_leaking_the_token(self) -> None:
        import io
        import urllib.error

        echoed = io.BytesIO(json.dumps({"error": {"message": f"bad token {self.TOKEN}"}}).encode())
        for error, expected in (
            (urllib.error.HTTPError(f"{self.BASE}/{self.SERVICE}", 400, "Bad Request", {}, echoed), "HTTP 400"),
            (urllib.error.URLError(f"unreachable with {self.TOKEN}"), "URLError"),
            (TimeoutError(self.TOKEN), "TimeoutError"),
        ):
            with self.subTest(expected=expected):
                result, _captured = self._call(method="PATCH", body={}, error=error)
                self.assertIsInstance(result, RuntimeError)
                self.assertIn(expected, str(result))
                self.assertIn(f"/services/{self.SERVICE}", str(result))
                self._assert_no_token(result)
        for response in (["not", "an", "object"], "text"):
            result, _captured = self._call(response=response)
            self.assertIsInstance(result, RuntimeError)
            self.assertIn("non-object", str(result))

    def test_patch_waits_for_the_operation_and_validates_it(self) -> None:
        import traceback
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        op_name = "projects/oday-staging-proj/locations/asia-east1/operations/abc"
        cases = {
            "done-after-poll": ([{"name": op_name, "done": False}, {"name": op_name, "done": True}], None),
            "malformed-name": ([{"name": "https://evil.example/x", "done": False}], "did not return an operation"),
            "readback-mismatch": (
                [{"name": op_name, "done": False}, {"name": op_name + "x", "done": True}],
                "operation readback does not match",
            ),
            "error": (
                [{"name": op_name, "done": False}, {"name": op_name, "done": True, "error": {"code": 3, "message": "x"}}],
                "status code 3",
            ),
        }
        for case, (responses, failure) in cases.items():
            with self.subTest(case=case):
                calls: list[tuple[str, str, str]] = []
                queue = list(responses)

                def request(
                    method: str, url: str, token: str, *, calls: list = calls, queue: list = queue, **_kwargs: Any
                ) -> Any:
                    calls.append((method, url, token))
                    return queue.pop(0)

                with patch.object(lifecycle, "_live_cloud_run_v2_request", side_effect=request), patch.object(
                    lifecycle, "_live_gcloud", return_value=self.TOKEN
                ) as cloud, patch.object(lifecycle, "_CLOUD_RUN_V2_OPERATION_POLL_SECONDS", 0):
                    services = lifecycle._LiveCloudRunV2Services(
                        project_id="oday-staging-proj", region="asia-east1", gcloud_bin="gcloud"
                    )
                    if failure is None:
                        services.patch(self.SERVICE, {"traffic": []}, update_mask="template,traffic",
                                       force_new_revision=True)
                    else:
                        with self.assertRaisesRegex(RuntimeError, failure) as ctx:
                            services.patch(self.SERVICE, {"traffic": []}, update_mask="traffic")
                        self.assertNotIn(self.TOKEN, "".join(traceback.format_exception(ctx.exception)))
                self.assertTrue(all(token == self.TOKEN for _m, _u, token in calls))
                self.assertTrue(all(call.args[0] == ["auth", "print-access-token"] for call in cloud.call_args_list))
                if failure is None:
                    self.assertEqual(
                        calls[0][:2],
                        ("PATCH", f"{self.BASE}/{self.SERVICE}?forceNewRevision=true&updateMask=template%2Ctraffic"),
                    )
                    self.assertEqual(calls[1][:2], ("GET", f"https://run.googleapis.com/v2/{op_name}"))
                if case == "malformed-name":
                    self.assertEqual(len(calls), 1)

    def test_operation_that_never_finishes_times_out(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        op = {"name": "projects/p/locations/r/operations/slow", "done": False}
        with patch.object(lifecycle, "_live_cloud_run_v2_request", return_value=op), patch.object(
            lifecycle, "_live_gcloud", return_value=self.TOKEN
        ), patch.object(lifecycle, "_CLOUD_RUN_V2_OPERATION_TIMEOUT_SECONDS", 0):
            services = lifecycle._LiveCloudRunV2Services(project_id="p", region="r", gcloud_bin="gcloud")
            with self.assertRaisesRegex(RuntimeError, "did not finish") as ctx:
                services.patch(self.SERVICE, {}, update_mask="traffic")
        self.assertNotIn(self.TOKEN, str(ctx.exception))

    def test_empty_deployer_token_refuses_before_any_request(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        with patch.object(lifecycle, "_live_cloud_run_v2_request") as request, patch.object(
            lifecycle, "_live_gcloud", return_value=""
        ):
            services = lifecycle._LiveCloudRunV2Services(project_id="p", region="r", gcloud_bin="gcloud")
            with self.assertRaisesRegex(RuntimeError, "access token for Cloud Run Admin API v2 is empty"):
                services.get(self.SERVICE)
        request.assert_not_called()


class _FakeStagingLoadBalancer:
    """In-memory gcloud for the persistent console-staging load balancer.

    Answers only the compute commands the lifecycle issues and records every
    call, so tests can assert the order of backend mutations.
    """

    PROJECT = "oday-staging-proj"
    REGION = "asia-east1"
    ADDRESS = "34.120.0.10"

    def __init__(
        self,
        *,
        groups: Sequence[str] = (),
        exists: bool = True,
        neg_services: Mapping[str, str] | None = None,
        cert_status: str = "ACTIVE",
        domain_status: str = "ACTIVE",
        ssl_policy: str = "oday-staging-web-lb",
        min_tls_version: str = "TLS_1_2",
    ) -> None:
        self.ssl_policy = ssl_policy
        self.min_tls_version = min_tls_version
        self.groups = list(groups)
        self.exists = exists
        self.neg_services = dict(neg_services or {})
        self.cert_status = cert_status
        self.domain_status = domain_status
        self.calls: list[list[str]] = []

    @classmethod
    def neg_url(cls, name: str, region: str = "") -> str:
        return (
            "https://www.googleapis.com/compute/v1/projects/"
            f"{cls.PROJECT}/regions/{region or cls.REGION}/networkEndpointGroups/{name}"
        )

    def __call__(self, args: Sequence[str], **_kwargs: Any) -> str:
        from product_ops.deployment.staging_lifecycle import STAGING_WEB_LOAD_BALANCER_NAME as name

        argv = list(args)
        self.calls.append(argv)
        option = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in argv if a.startswith("--") and "=" in a}
        base = "https://www.googleapis.com/compute/v1/projects/" + self.PROJECT
        if argv[:3] == ["compute", "backend-services", "list"]:
            assert option["--filter"] == f"name={name}"
            if not self.exists:
                return "[]"
            return json.dumps([{"name": name, "backends": [{"group": g} for g in self.groups]}])
        if argv[:3] == ["compute", "backend-services", "remove-backend"]:
            assert argv[3] == name and "--global" in argv
            self.groups.remove(
                self.neg_url(option["--network-endpoint-group"], option["--network-endpoint-group-region"])
            )
            return ""
        if argv[:3] == ["compute", "backend-services", "add-backend"]:
            assert argv[3] == name and "--global" in argv
            region = option["--network-endpoint-group-region"]
            if any(f"/regions/{region}/" in group for group in self.groups):
                raise RuntimeError("a backend service holds one serverless NEG per region")
            self.groups.append(self.neg_url(option["--network-endpoint-group"], region))
            return ""
        if argv[:3] == ["compute", "network-endpoint-groups", "describe"]:
            return json.dumps({"name": argv[3], "cloudRun": {"service": self.neg_services.get(argv[3], "")}})
        if argv[:3] == ["compute", "forwarding-rules", "describe"]:
            return json.dumps(
                {
                    "IPAddress": self.ADDRESS,
                    "portRange": "443-443",
                    "target": f"{base}/global/targetHttpsProxies/{name}",
                }
            )
        if argv[:3] == ["compute", "target-https-proxies", "describe"]:
            return json.dumps(
                {
                    "sslCertificates": [f"{base}/global/sslCertificates/{name}-abcd1234"],
                    **({"sslPolicy": f"{base}/global/sslPolicies/{self.ssl_policy}"} if self.ssl_policy else {}),
                }
            )
        if argv[:3] == ["compute", "ssl-policies", "describe"]:
            assert argv[3] == name and "--global" in argv
            return json.dumps({"name": name, "profile": "MODERN", "minTlsVersion": self.min_tls_version})
        if argv[:3] == ["compute", "ssl-certificates", "describe"]:
            return json.dumps(
                {
                    "type": "MANAGED",
                    "managed": {
                        "domains": ["console-staging.oday-plus.com.tw"],
                        "status": self.cert_status,
                        "domainStatus": {"console-staging.oday-plus.com.tw": self.domain_status},
                    },
                }
            )
        if argv[0] == "iam":
            return argv[3]
        raise AssertionError(f"unexpected gcloud call {argv}")

    def mutations(self) -> list[tuple[str, str]]:
        return [
            (call[2], next(a.split("=", 1)[1] for a in call if a.startswith("--network-endpoint-group=")))
            for call in self.calls
            if call[:2] == ["compute", "backend-services"] and call[2] in {"add-backend", "remove-backend"}
        ]


class StagingWebLoadBalancerBackendTests(unittest.TestCase):
    """One step moves console-staging.oday-plus.com.tw between releases."""

    def _set(self, cloud: _FakeStagingLoadBalancer, neg: str, *, attached: bool) -> list[str]:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        with patch.object(lifecycle, "_live_gcloud", side_effect=cloud):
            return lifecycle.set_staging_web_load_balancer_backend(
                project_id=cloud.PROJECT,
                region=cloud.REGION,
                network_endpoint_group=neg,
                attached=attached,
            )

    def test_attach_replaces_the_previous_release_before_adding_this_one(self) -> None:
        cloud = _FakeStagingLoadBalancer(groups=[_FakeStagingLoadBalancer.neg_url("stg-old-web-neg")])
        final = self._set(cloud, "stg-new-web-neg", attached=True)
        self.assertEqual(
            cloud.mutations(), [("remove-backend", "stg-old-web-neg"), ("add-backend", "stg-new-web-neg")]
        )
        self.assertEqual(final, [_FakeStagingLoadBalancer.neg_url("stg-new-web-neg")])

    def test_attach_is_idempotent(self) -> None:
        cloud = _FakeStagingLoadBalancer(groups=[_FakeStagingLoadBalancer.neg_url("stg-new-web-neg")])
        self._set(cloud, "stg-new-web-neg", attached=True)
        self.assertEqual(cloud.mutations(), [])

    def test_attach_fails_closed_without_the_persistent_load_balancer(self) -> None:
        cloud = _FakeStagingLoadBalancer(exists=False)
        with self.assertRaisesRegex(RuntimeError, "oday-staging-web-lb does not exist.*load_balancer.tf"):
            self._set(cloud, "stg-new-web-neg", attached=True)
        self.assertEqual(cloud.mutations(), [])

    def test_detach_removes_only_this_release_and_never_a_newer_one(self) -> None:
        newer = _FakeStagingLoadBalancer.neg_url("stg-new-web-neg")
        cloud = _FakeStagingLoadBalancer(groups=[newer])
        self.assertEqual(self._set(cloud, "stg-old-web-neg", attached=False), [newer])
        self.assertEqual(cloud.mutations(), [])

        cloud = _FakeStagingLoadBalancer(groups=[_FakeStagingLoadBalancer.neg_url("stg-old-web-neg")])
        self.assertEqual(self._set(cloud, "stg-old-web-neg", attached=False), [])
        self.assertEqual(cloud.mutations(), [("remove-backend", "stg-old-web-neg")])

    def test_detach_without_a_load_balancer_is_a_no_op(self) -> None:
        cloud = _FakeStagingLoadBalancer(exists=False)
        self.assertEqual(self._set(cloud, "stg-old-web-neg", attached=False), [])
        self.assertEqual(cloud.mutations(), [])

    def test_a_backend_that_is_not_a_release_neg_in_this_project_is_refused(self) -> None:
        foreign = "https://www.googleapis.com/compute/v1/projects/other-proj/regions/asia-east1/networkEndpointGroups/x"
        cloud = _FakeStagingLoadBalancer(groups=[foreign])
        with self.assertRaisesRegex(RuntimeError, "refusing to change it"):
            self._set(cloud, "stg-new-web-neg", attached=True)
        self.assertEqual(cloud.mutations(), [])


class StagingWebCustomDomainStageTests(unittest.TestCase):
    """The web_custom_domain verify stage: attach, then DNS, certificate, HTTPS."""

    def setUp(self) -> None:
        self.release_id = "odp-20260824-001"
        self.candidate_sha = "a" * 40
        self.manifest_digest = "sha256:" + "b" * 64
        self.project_id = _FakeStagingLoadBalancer.PROJECT
        self.now = datetime(2026, 8, 27, 6, 0, 0, tzinfo=UTC)
        self.outputs = EphemeralStagingVerificationAndHoldTests._valid_outputs(self)

    def _run(
        self,
        cloud: _FakeStagingLoadBalancer,
        *,
        resolved: Sequence[str],
        https: Sequence[tuple[bool, str]] = ((True, ""),),
    ) -> tuple[Mapping[str, Any], list[tuple[str, str]]]:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        readbacks: list[tuple[str, str]] = []
        answers = list(https)

        def web(origin: str, *, transport_token: str, correlation_id: str) -> tuple[bool, str]:
            readbacks.append((origin, transport_token))
            return answers.pop(0) if len(answers) > 1 else answers[0]

        with patch.object(lifecycle, "_live_gcloud", side_effect=cloud), \
                patch.object(lifecycle, "_live_resolved_addresses", return_value=list(resolved)), \
                patch.object(lifecycle, "_live_web_operator_requires_login", side_effect=web), \
                patch.object(lifecycle, "STAGING_WEB_CUSTOM_DOMAIN_POLL_SECONDS", 0.0), \
                patch.object(lifecycle, "STAGING_WEB_CUSTOM_DOMAIN_DEADLINE_SECONDS", 0.0):
            executor = lifecycle.make_live_rehearsal_executor(
                self.outputs,
                project_id=self.project_id,
                region=cloud.REGION,
                operator_identity=self.outputs["staging_runtime_service_account"],
            )
            return executor("web_custom_domain", {}), readbacks

    def _cloud(self, **kwargs: Any) -> _FakeStagingLoadBalancer:
        return _FakeStagingLoadBalancer(
            neg_services={
                self.outputs["staging_web_network_endpoint_group"]: self.outputs["staging_web_service_name"]
            },
            **kwargs,
        )

    def test_dns_readback_returns_every_address_or_nothing(self) -> None:
        import socket
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        answers = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("34.120.0.10", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("34.120.0.10", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0)),
        ]
        with patch.object(lifecycle.socket, "getaddrinfo", return_value=answers):
            self.assertEqual(lifecycle._live_resolved_addresses("h"), ["2001:db8::1", "34.120.0.10"])
        with patch.object(lifecycle.socket, "getaddrinfo", side_effect=socket.gaierror("NXDOMAIN")):
            self.assertEqual(lifecycle._live_resolved_addresses("h"), [])

    def test_stage_sits_after_the_web_smoke_and_before_the_gate(self) -> None:
        from product_ops.deployment.staging_lifecycle import REHEARSAL_STAGE_NAMES

        index = REHEARSAL_STAGE_NAMES.index("web_custom_domain")
        self.assertEqual(REHEARSAL_STAGE_NAMES[index - 1], "api_web_authenticated_smoke")
        self.assertLess(index, REHEARSAL_STAGE_NAMES.index("live_e2e_gate"))

    def test_serving_domain_attaches_this_release_and_proves_https_anonymously(self) -> None:
        from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

        cloud = self._cloud(groups=[_FakeStagingLoadBalancer.neg_url("stg-previous-web-neg")])
        result, readbacks = self._run(cloud, resolved=[cloud.ADDRESS])

        self.assertTrue(result["success"], result)
        self.assertEqual(result["endpoint"], f"{STAGING_WEB_PUBLIC_ORIGIN}/operator")
        neg = self.outputs["staging_web_network_endpoint_group"]
        self.assertEqual(cloud.mutations(), [("remove-backend", "stg-previous-web-neg"), ("add-backend", neg)])
        self.assertEqual(cloud.groups, [_FakeStagingLoadBalancer.neg_url(neg)])
        # Through the load balancer as a browser: no Cloud Run transport token.
        self.assertEqual(readbacks, [(STAGING_WEB_PUBLIC_ORIGIN, "")])
        proof = result["custom_domain"]
        self.assertEqual(proof["host"], "console-staging.oday-plus.com.tw")
        self.assertEqual(proof["address"], cloud.ADDRESS)
        self.assertEqual(proof["dns"], [cloud.ADDRESS])
        self.assertEqual((proof["certificate_status"], proof["domain_status"]), ("ACTIVE", "ACTIVE"))
        self.assertEqual((proof["ssl_policy"], proof["min_tls_version"]), ("oday-staging-web-lb", "TLS_1_2"))
        self.assertEqual(proof["network_endpoint_group"], neg)

    def test_proxy_without_the_tls12_ssl_policy_fails(self) -> None:
        for overrides, message in (
            ({"ssl_policy": ""}, "does not carry the oday-staging-web-lb SSL policy"),
            ({"ssl_policy": "other-policy"}, "does not carry the oday-staging-web-lb SSL policy"),
            ({"min_tls_version": "TLS_1_0"}, "allows TLS_1_0 minimum TLS; expected TLS_1_2"),
        ):
            with self.subTest(**overrides):
                cloud = self._cloud(**overrides)
                with self.assertRaisesRegex(RuntimeError, message):
                    self._run(cloud, resolved=[cloud.ADDRESS])

    def test_unpointed_dns_fails_naming_the_registrar_a_record(self) -> None:
        cloud = self._cloud(cert_status="PROVISIONING", domain_status="FAILED_NOT_VISIBLE")
        result, readbacks = self._run(cloud, resolved=[])

        self.assertFalse(result["success"])
        self.assertIn(f"A record console-staging.oday-plus.com.tw -> {cloud.ADDRESS}", result["detail"])
        self.assertIn("PROVISIONING", result["detail"])
        self.assertEqual(readbacks, [], "HTTPS must not be probed before DNS and the certificate are ready")
        # The release is still attached: the domain follows it once DNS points.
        self.assertEqual(len(cloud.groups), 1)

    def test_dns_pointing_elsewhere_or_extra_records_fail(self) -> None:
        for resolved in (["203.0.113.7"], [_FakeStagingLoadBalancer.ADDRESS, "2001:db8::1"]):
            with self.subTest(resolved=resolved):
                result, _ = self._run(self._cloud(), resolved=resolved)
                self.assertFalse(result["success"])
                self.assertIn("the registrar must publish only an A record", result["detail"])

    def test_https_failure_after_the_deadline_fails(self) -> None:
        cloud = self._cloud()
        result, readbacks = self._run(cloud, resolved=[cloud.ADDRESS], https=[(False, "status=502")])
        self.assertFalse(result["success"])
        self.assertIn(
            "HTTPS readback of https://console-staging.oday-plus.com.tw/operator failed: status=502",
            result["detail"],
        )
        self.assertEqual(len(readbacks), 1)

    def test_a_neg_routing_to_another_service_is_never_attached(self) -> None:
        cloud = _FakeStagingLoadBalancer(
            neg_services={self.outputs["staging_web_network_endpoint_group"]: "other-web"}
        )
        with self.assertRaisesRegex(RuntimeError, "does not route to this release's Web service"):
            self._run(cloud, resolved=[cloud.ADDRESS])
        self.assertEqual(cloud.mutations(), [])

    def test_receipt_carries_the_secret_free_domain_proof(self) -> None:
        from product_ops.deployment import staging_lifecycle as lifecycle

        proof = {"host": "console-staging.oday-plus.com.tw", "address": "34.120.0.10"}
        stages_called: list[str] = []

        def executor(stage: str, _context: Mapping[str, Any]) -> Mapping[str, Any]:
            stages_called.append(stage)
            if stage == "web_custom_domain":
                return {"success": False, "status": "failed", "detail": "DNS not pointed", "custom_domain": proof}
            return {"success": True}

        with tempfile.TemporaryDirectory() as tmpdir:
            state_dir = Path(tmpdir)
            EphemeralStagingVerificationAndHoldTests._seed_live_state(self, state_dir)
            marker_path = lifecycle._lifecycle_state_path(self.release_id, state_dir)
            seeded = json.loads(marker_path.read_text(encoding="utf-8"))
            marker_path.write_text(json.dumps({**seeded, "outputs": self.outputs}), encoding="utf-8")
            receipt = lifecycle.verify_ephemeral_staging(
                release_id=self.release_id,
                candidate_sha=self.candidate_sha,
                manifest_digest=self.manifest_digest,
                project_id=self.project_id,
                state_dir=state_dir,
                operator_identity=self.outputs["staging_runtime_service_account"],
                lifecycle_outputs=self.outputs,
                stage_executor=executor,
                now=self.now,
                release_profile="core-ops",
            )
        self.assertFalse(receipt.success)
        stage = next(row for row in receipt.resources if row["stage"] == "web_custom_domain")
        self.assertEqual(stage["proof"]["custom_domain"], proof)
        self.assertTrue(any("web_custom_domain failed. DNS not pointed" in error for error in receipt.errors))
        self.assertNotIn("live_e2e_gate", stages_called)
        gate = next(row for row in receipt.resources if row["stage"] == "live_e2e_gate")
        self.assertFalse(gate["success"])
        self.assertIn("before signing in", gate["details"])


class StagingWebOriginLiveGateRegressionTests(unittest.TestCase, _StagingLifecycleVerifyMixin):
    """DEV-FIX-EE3D05FD80DCDF99: isolate direct 307 + public preflight pass vs formal gate failure."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.fx = _load_gate_fixtures()

    def setUp(self) -> None:
        StagingLiveE2EGateTests.setUp(self)

    def _run_verify(
        self,
        *,
        gate_operator_responses: Sequence[Any],
        gate_login_responses: Sequence[Any] = (),
        formal_gate_mutation: Any = None,
        fresh_admin: bool = True,
        bootstrap_expires_at: datetime | None = None,
    ) -> tuple[Any, str, _StagingReleaseEdge]:
        import urllib.request
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        base = self.fx.base
        outputs = self.outputs
        public_origin = lifecycle.STAGING_WEB_PUBLIC_ORIGIN
        direct_web_origin = outputs["staging_web_uri"].rstrip("/")
        app = self._app()
        cloud = _FakeStagingLoadBalancer(
            neg_services={outputs["staging_web_network_endpoint_group"]: outputs["staging_web_service_name"]}
        )
        preflight_operator = base.response(307, location=f"{public_origin}{base.LOGIN_LANDING}")
        preflight_login = base.response(200)
        direct_web_routes = {
            "/operator": base.response(307, location=f"{direct_web_origin}{base.LOGIN_LANDING}"),
            base.LOGIN_LANDING: base.response(200, {"status": "ok"}),
        }
        public_web_queues: dict[str, list[Any]] = {
            "/operator": [preflight_operator, *gate_operator_responses],
            base.LOGIN_LANDING: [preflight_login, *gate_login_responses],
            "/login": [base.response(200)],
        }

        edge = self._edge(
            app,
            public_web_origin=public_origin,
            direct_web_routes=direct_web_routes,
            public_web_queues=public_web_queues,
        )
        orig_web_url = self.fx.base.WEB_URL
        orig_username = self.fx.USERNAME
        orig_urlopen = urllib.request.urlopen
        orig_build_opener = urllib.request.build_opener
        orig_opener = urllib.request._opener
        orig_gcloud = lifecycle._live_gcloud
        status_sink: dict[str, str] = {}
        gate = lifecycle._live_e2e_gate()
        real_check_web_login = gate._check_web_login
        real_password_journey = gate._check_dev_admin_session
        clock = self.fx.base.FakeClock()
        self.gate_clock = clock
        self.web_login_options = []

        def check_web_login(*, http: Any, web_url: str, checks: Any, **options: Any) -> None:
            # The direct-service smoke and the public preflight share this very
            # function, so a mutation is applied in the formal gate stage only.
            self.web_login_options.append((edge.current_stage, frozenset(options)))
            if edge.current_stage == "live_e2e_gate":
                # The retry waits run on an injected clock, never in real time.
                options.update(monotonic=clock.monotonic, sleep=clock.sleep)
            if formal_gate_mutation is None or edge.current_stage != "live_e2e_gate":
                real_check_web_login(http=http, web_url=web_url, checks=checks, **options)
            else:
                formal_gate_mutation(
                    real_check_web_login, http=http, web_url=web_url, checks=checks, **options
                )

        try:
            with patch.object(gate, "_check_web_login", check_web_login):
                receipt = self._verify(
                    edge,
                    real_stages=("api_web_authenticated_smoke", "web_custom_domain", "live_e2e_gate"),
                    cloud=cloud,
                    patch_web_helpers=False,
                    attach_admin_web=True,
                    fresh_admin=fresh_admin,
                    bootstrap_expires_at=bootstrap_expires_at,
                    status_sink=status_sink,
                )
        finally:
            self.assertEqual(self.fx.base.WEB_URL, orig_web_url)
            self.assertEqual(self.fx.USERNAME, orig_username)
            self.assertIs(urllib.request.urlopen, orig_urlopen)
            self.assertIs(urllib.request.build_opener, orig_build_opener)
            self.assertIs(urllib.request._opener, orig_opener)
            self.assertIs(lifecycle._live_gcloud, orig_gcloud)
            self.assertIs(gate._check_web_login, real_check_web_login)
            self.assertIs(gate._check_dev_admin_session, real_password_journey)
        # Only the formal gate records tries, so only the formal gate retries.
        for stage, options in self.web_login_options:
            self.assertEqual(
                options,
                {"attempts", "monotonic", "sleep"} if stage == "live_e2e_gate" else frozenset(),
                stage,
            )
        return receipt, status_sink["status"], edge

    def _assert_web_probe_exchanges(
        self,
        edge: _StagingReleaseEdge,
        *,
        expected_public_probes: Sequence[tuple[str, str, str, int, str]],
    ) -> None:
        base = self.fx.base
        direct_origin = self.outputs["staging_web_uri"].rstrip("/")

        self.assertEqual(edge.unexpected_origin_calls, [])
        self.assertEqual(
            edge.direct_web_calls,
            [
                ("/operator", True, 307, f"{direct_origin}{base.LOGIN_LANDING}"),
                (base.LOGIN_LANDING, True, 200, ""),
            ],
        )
        # Everything the gate's real password journey did not send is a public
        # login probe, whatever its path and whether or not it carries Cookie.
        probes = [call for call in edge.public_web_calls if not call.password_journey]
        for call in probes:
            self.assertEqual(call.credential_headers, (), f"public login probe sent credentials: {call}")
        for call in probes[len(expected_public_probes):]:
            self.fail(f"unexpected extra public login probe: {call}")
        self.assertEqual(
            [(call.stage, call.method, call.path, call.status, call.location) for call in probes],
            list(expected_public_probes),
        )
        journey = [call for call in edge.public_web_calls if call.password_journey]
        self.assertEqual(edge.password_journey_runs, 1)
        self.assertTrue(journey)
        self.assertEqual({call.stage for call in journey}, {"live_e2e_gate"})
        # Probes first, then the journey as one unbroken run.
        self.assertEqual([*probes, *journey], edge.public_web_calls)
        for call in journey:
            self.assertFalse(
                {"authorization", "x-serverless-authorization"} & set(call.credential_headers),
                f"password journey sent an API credential: {call}",
            )

    def _assert_deidentified_live_gate_receipt(
        self,
        receipt: Any,
        gate_stage: Mapping[str, Any],
        *,
        forbidden_literals: Sequence[str] = (),
        bootstrap_execution: str = "succeeded",
    ) -> None:
        self.assertEqual(set(gate_stage["proof"].keys()), {"status", "admin_bootstrap", "live_e2e_gate"})
        self.assertEqual(
            gate_stage["proof"]["admin_bootstrap"],
            {
                "job": self.outputs["staging_admin_bootstrap_job_name"],
                "execution": bootstrap_execution,
            },
        )
        proof = gate_stage["proof"]["live_e2e_gate"]
        self.assertEqual(
            set(proof.keys()),
            {
                "ok",
                "release_profile",
                "checks",
                "web_login_attempts",
                "blocking_dependencies",
                "full_acceptance_status",
                "secret_values_redacted",
            },
        )
        self.assertTrue(proof["secret_values_redacted"])
        self.assertEqual(
            set(proof["release_profile"].keys()),
            {"name", "model_readiness_claimed", "full_product_acceptance_claimed"},
        )
        for check in proof["checks"]:
            self.assertEqual(set(check.keys()), {"name", "ok"})
        self.assertTrue(proof["web_login_attempts"])
        for row in proof["web_login_attempts"]:
            self.assertEqual(
                set(row), {"path", "attempt", "at", "elapsed_seconds", "status", "transport_failed"}
            )
        self.assertNotIn("returnTo", json.dumps(proof["web_login_attempts"]))
        self.assertTrue(receipt.metadata["secret_values_redacted"])
        serialized = json.dumps(receipt.to_dict())
        for secret in (
            "id-token-aud:",
            self.fx.PASSWORD,
            self.fx.INITIAL_PASSWORD,
            self.fx.SESSION_VALUE,
            self.fx.FRESH_SESSION_VALUE,
            self.fx.ADMIN_ACCOUNT_ID,
            self.outputs["staging_admin_account"]["username"],
            *forbidden_literals,
        ):
            self.assertNotIn(secret, serialized)

    def _receipt_tries(self, receipt: Any) -> list[tuple[str, int, float, int, bool]]:
        proof = self._stage(receipt, "live_e2e_gate")["proof"]["live_e2e_gate"]
        return [
            (row["path"], row["attempt"], row["elapsed_seconds"], row["status"], row["transport_failed"])
            for row in proof["web_login_attempts"]
        ]

    def test_formal_gate_502_then_307_verifies_release_and_receipt_keeps_every_try(self) -> None:
        """Run 52387924212's sequence: it failed the whole release before the retry."""

        from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

        base = self.fx.base
        login_url = f"{STAGING_WEB_PUBLIC_ORIGIN}{base.LOGIN_LANDING}"
        receipt, marker_status, edge = self._run_verify(
            gate_operator_responses=[base.response(502), base.response(307, location=login_url)],
            gate_login_responses=[base.response(200)],
        )

        self.assertTrue(receipt.success, receipt.errors)
        self.assertEqual(marker_status, "verified")
        self._assert_web_probe_exchanges(
            edge,
            expected_public_probes=[
                ("web_custom_domain", "GET", "/operator", 307, login_url),
                ("web_custom_domain", "GET", base.LOGIN_LANDING, 200, ""),
                ("live_e2e_gate", "GET", "/operator", 502, ""),
                ("live_e2e_gate", "GET", "/operator", 307, login_url),
                ("live_e2e_gate", "GET", base.LOGIN_LANDING, 200, ""),
            ],
        )
        gate_stage = self._stage(receipt, "live_e2e_gate")
        proof = gate_stage["proof"]["live_e2e_gate"]
        self.assertIn({"name": "auth:web_operator_requires_login", "ok": True}, proof["checks"])
        self.assertEqual(
            self._receipt_tries(receipt),
            [
                ("/operator", 1, 0.0, 502, False),
                ("/operator", 2, 5.0, 307, False),
                ("/login", 1, 5.0, 200, False),
            ],
        )
        self.assertEqual(self.gate_clock.value, 5.0)
        self._assert_deidentified_live_gate_receipt(receipt, gate_stage)

    def test_direct_307_and_public_preflight_pass_but_formal_gate_502_fails_and_blocks_verified(self) -> None:
        from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

        base = self.fx.base
        preflight_login_url = f"{STAGING_WEB_PUBLIC_ORIGIN}{base.LOGIN_LANDING}"
        # A fifth request would find the good redirect; it must never be sent.
        receipt, marker_status, edge = self._run_verify(
            gate_operator_responses=[
                *[base.response(502)] * 4,
                base.response(307, location=preflight_login_url),
            ],
            gate_login_responses=[base.response(200)],
        )

        self.assertEqual(self._stage(receipt, "api_web_authenticated_smoke")["status"], "passed")
        self._assert_web_probe_exchanges(
            edge,
            expected_public_probes=[
                ("web_custom_domain", "GET", "/operator", 307, preflight_login_url),
                ("web_custom_domain", "GET", base.LOGIN_LANDING, 200, ""),
                *[("live_e2e_gate", "GET", "/operator", 502, "")] * 4,
            ],
        )
        self.assertEqual(
            self._receipt_tries(receipt),
            [("/operator", n, 5.0 * (n - 1), 502, False) for n in (1, 2, 3, 4)],
        )
        self.assertEqual(self.gate_clock.value, 15.0)
        domain_stage = self._stage(receipt, "web_custom_domain")
        self.assertEqual(domain_stage["status"], "passed")
        self.assertEqual(domain_stage["proof"]["custom_domain"]["host"], "console-staging.oday-plus.com.tw")

        gate_stage = self._stage(receipt, "live_e2e_gate")
        self.assertFalse(gate_stage["success"])
        self.assertEqual(gate_stage["status"], "failed")
        proof = gate_stage["proof"]["live_e2e_gate"]
        self.assertFalse(proof["ok"])
        self.assertIn({"name": "auth:web_operator_requires_login", "ok": False}, proof["checks"])
        self.assertIn("auth", proof["blocking_dependencies"])
        self.assertEqual(proof["full_acceptance_status"], "NOT_ADMITTED")
        self.assertFalse(proof["release_profile"]["full_product_acceptance_claimed"])

        self.assertFalse(receipt.success)
        self.assertTrue(receipt.remediation_required)
        self.assertEqual(marker_status, "verification_failed")
        self.assertNotEqual(marker_status, "verified")
        self.assertTrue(
            any(
                "operator status=502 (expected redirect to /login) attempts: /operator=4" in err
                for err in receipt.errors
            ),
            receipt.errors,
        )
        self._assert_deidentified_live_gate_receipt(receipt, gate_stage)

    def test_public_origin_307_same_origin_login_200_passes_and_verifies_release(self) -> None:
        from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

        base = self.fx.base
        login_url = f"{STAGING_WEB_PUBLIC_ORIGIN}{base.LOGIN_LANDING}"
        receipt, marker_status, edge = self._run_verify(
            gate_operator_responses=[base.response(307, location=login_url)],
            gate_login_responses=[base.response(200)],
        )

        self.assertTrue(receipt.success, receipt.errors)
        self.assertFalse(receipt.remediation_required)
        self.assertEqual(marker_status, "verified")
        self._assert_web_probe_exchanges(
            edge,
            expected_public_probes=[
                ("web_custom_domain", "GET", "/operator", 307, login_url),
                ("web_custom_domain", "GET", base.LOGIN_LANDING, 200, ""),
                ("live_e2e_gate", "GET", "/operator", 307, login_url),
                ("live_e2e_gate", "GET", base.LOGIN_LANDING, 200, ""),
            ],
        )
        journey_calls = {
            (call.method, call.path) for call in edge.public_web_calls if call.password_journey
        }
        for expected_journey_call in (
            ("POST", "/login"),
            ("GET", "/auth/session"),
            ("GET", "/operator?view=admin"),
            ("POST", "/auth/logout"),
        ):
            self.assertIn(expected_journey_call, journey_calls)
        for stage_name in ("api_web_authenticated_smoke", "web_custom_domain", "live_e2e_gate"):
            self.assertEqual(self._stage(receipt, stage_name)["status"], "passed")
        gate_stage = self._stage(receipt, "live_e2e_gate")
        proof = gate_stage["proof"]["live_e2e_gate"]
        self.assertTrue(proof["ok"])
        self.assertEqual(proof["blocking_dependencies"], [])
        self.assertIn({"name": "auth:web_operator_requires_login", "ok": True}, proof["checks"])
        self._assert_deidentified_live_gate_receipt(receipt, gate_stage)

    def test_actual_receipt_bootstrap_window_and_account_redaction(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        expiry = self.now + timedelta(hours=72)
        login_url = f"{lifecycle.STAGING_WEB_PUBLIC_ORIGIN}{self.fx.base.LOGIN_LANDING}"
        for offset, execution in (
            (-1, "succeeded"),
            (0, "skipped_bootstrap_window_expired"),
            (1, "skipped_bootstrap_window_expired"),
        ):
            with self.subTest(seconds_after_expiry=offset):
                gate_now = expiry + timedelta(seconds=offset)

                class _FrozenDatetime(datetime):
                    instant = gate_now

                    @classmethod
                    def now(cls, tz: Any = None) -> datetime:
                        return cls.instant if tz is None else cls.instant.astimezone(tz)

                with patch.object(lifecycle, "datetime", _FrozenDatetime):
                    receipt, marker_status, edge = self._run_verify(
                        gate_operator_responses=[self.fx.base.response(307, location=login_url)],
                        gate_login_responses=[self.fx.base.response(200)],
                        fresh_admin=offset < 0,
                        bootstrap_expires_at=expiry,
                    )
                self.assertTrue(receipt.success, receipt.errors)
                self.assertEqual(marker_status, "verified")
                self._assert_web_probe_exchanges(
                    edge,
                    expected_public_probes=[
                        ("web_custom_domain", "GET", "/operator", 307, login_url),
                        ("web_custom_domain", "GET", self.fx.base.LOGIN_LANDING, 200, ""),
                        ("live_e2e_gate", "GET", "/operator", 307, login_url),
                        ("live_e2e_gate", "GET", self.fx.base.LOGIN_LANDING, 200, ""),
                    ],
                )
                self._assert_deidentified_live_gate_receipt(
                    receipt,
                    self._stage(receipt, "live_e2e_gate"),
                    bootstrap_execution=execution,
                )

    def test_public_origin_307_valid_redirect_but_failed_login_landing_blocks_verified(self) -> None:
        from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

        base = self.fx.base
        login_url = f"{STAGING_WEB_PUBLIC_ORIGIN}{base.LOGIN_LANDING}"
        cases = (
            ("502", 502, [*[base.response(502)] * 4, base.response(200)], ""),
            ("503", 503, [*[base.response(503)] * 4, base.response(200)], ""),
            ("500", 500, [base.response(500), base.response(200)], ""),
            (
                "307_loop",
                307,
                [base.response(307, location=login_url), base.response(200)],
                login_url,
            ),
            (
                "307_to_login",
                307,
                [base.response(307, location=f"{STAGING_WEB_PUBLIC_ORIGIN}/login")],
                f"{STAGING_WEB_PUBLIC_ORIGIN}/login",
            ),
        )
        for label, landing_status, gate_login_responses, landing_location in cases:
            tries = 4 if landing_status in (502, 503) else 1
            counted = f" attempts: /operator=1 /login={tries}" if tries > 1 else ""
            with self.subTest(case=label):
                receipt, marker_status, edge = self._run_verify(
                    gate_operator_responses=[base.response(307, location=login_url)],
                    gate_login_responses=gate_login_responses,
                )
                self._assert_web_probe_exchanges(
                    edge,
                    expected_public_probes=[
                        ("web_custom_domain", "GET", "/operator", 307, login_url),
                        ("web_custom_domain", "GET", base.LOGIN_LANDING, 200, ""),
                        ("live_e2e_gate", "GET", "/operator", 307, login_url),
                        *[
                            ("live_e2e_gate", "GET", base.LOGIN_LANDING, landing_status, landing_location)
                        ] * tries,
                    ],
                )
                self.assertFalse(receipt.success)
                self.assertEqual(marker_status, "verification_failed")
                gate_stage = self._stage(receipt, "live_e2e_gate")
                proof = gate_stage["proof"]["live_e2e_gate"]
                self.assertIn({"name": "auth:web_operator_requires_login", "ok": False}, proof["checks"])
                self.assertIn("auth", proof["blocking_dependencies"])
                self.assertTrue(
                    any(
                        f"operator status=307 login=status={landing_status} (expected 200){counted}" in err
                        for err in receipt.errors
                    ),
                    receipt.errors,
                )
                self._assert_deidentified_live_gate_receipt(receipt, gate_stage)

    def test_public_origin_307_origin_mismatch_or_bad_return_to_blocks_without_following_or_leaking(
        self,
    ) -> None:
        from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

        base = self.fx.base
        preflight_login_url = f"{STAGING_WEB_PUBLIC_ORIGIN}{base.LOGIN_LANDING}"
        cases = (
            (
                "direct_cloud_run_origin",
                f"{self.outputs['staging_web_uri']}/login?returnTo=%2Foperator&leak=direct-secret",
                "cross_origin",
            ),
            (
                "external_origin",
                "https://external.example.net/login?returnTo=%2Foperator&leak=ext-secret",
                "cross_origin",
            ),
            (
                "wrong_returnTo",
                f"{STAGING_WEB_PUBLIC_ORIGIN}/login?returnTo=%2Fadmin&leak=rt-secret",
                "wrong_returnTo",
            ),
            (
                "wrong_login_path",
                f"{STAGING_WEB_PUBLIC_ORIGIN}/signin?returnTo=%2Foperator&leak=path-secret",
                "wrong_login_path",
            ),
        )
        forbidden = ("direct-secret", "ext-secret", "rt-secret", "path-secret", "external.example.net")
        for label, location, expected_reason in cases:
            with self.subTest(case=label):
                receipt, marker_status, edge = self._run_verify(
                    gate_operator_responses=[base.response(307, location=location)],
                    gate_login_responses=[base.response(200)],
                )
                self._assert_web_probe_exchanges(
                    edge,
                    expected_public_probes=[
                        ("web_custom_domain", "GET", "/operator", 307, preflight_login_url),
                        ("web_custom_domain", "GET", base.LOGIN_LANDING, 200, ""),
                        ("live_e2e_gate", "GET", "/operator", 307, location),
                    ],
                )
                self.assertFalse(receipt.success)
                self.assertEqual(marker_status, "verification_failed")
                gate_stage = self._stage(receipt, "live_e2e_gate")
                proof = gate_stage["proof"]["live_e2e_gate"]
                self.assertIn({"name": "auth:web_operator_requires_login", "ok": False}, proof["checks"])
                self.assertIn("auth", proof["blocking_dependencies"])
                self.assertTrue(
                    any(
                        f"operator status=307 redirect={expected_reason}" in err
                        for err in receipt.errors
                    ),
                    receipt.errors,
                )
                self._assert_deidentified_live_gate_receipt(
                    receipt, gate_stage, forbidden_literals=forbidden
                )

    def test_receipt_admits_only_the_gates_own_attempt_values(self) -> None:
        from product_ops.deployment.staging_lifecycle import staging_live_gate_proof

        good = {
            "path": "/operator",
            "attempt": 1,
            "at": "2026-12-28T21:38:16.123+00:00",
            "elapsed_seconds": 0.0,
            "status": 502,
            "transport_failed": False,
        }
        second = {**good, "attempt": 2, "elapsed_seconds": 5.0, "status": 0, "transport_failed": True}
        login = {**good, "path": "/login", "status": 200, "elapsed_seconds": 60}

        def proof(rows: Any) -> Any:
            return staging_live_gate_proof({"ok": True, "web_login_attempts": rows})["web_login_attempts"]

        self.assertEqual(proof([good, second, login]), [good, second, login])
        self.assertEqual(proof([]), [])
        # A gate that stopped before the Web check has no record at all.
        self.assertEqual(staging_live_gate_proof({"ok": False})["web_login_attempts"], [])

        def without(name: str) -> dict[str, Any]:
            return {key: value for key, value in good.items() if key != name}

        secret = "tok-secret"
        cases: dict[str, Any] = {
            "not_a_list": {"0": good},
            "none": None,
            "row_not_a_mapping": [secret],
            "extra_field": [{**good, "cookie": secret}],
            "missing_field": [without("status")],
            "query_in_path": [{**good, "path": f"/login?returnTo=%2Foperator&code={secret}"}],
            "other_path": [{**good, "path": f"/{secret}"}],
            "path_type": [{**good, "path": ["/operator"]}],
            "attempt_bool": [{**good, "attempt": True}],
            "attempt_text": [{**good, "attempt": "1"}],
            "attempt_zero": [{**good, "attempt": 0}],
            "attempt_gap": [good, {**good, "attempt": 3}],
            "attempt_repeated": [good, good],
            "attempt_over_limit": [{**good, "attempt": n} for n in range(1, 6)],
            "at_free_text": [{**good, "at": secret}],
            "at_trailing_text": [{**good, "at": f"{good['at']} {secret}"}],
            "at_trailing_newline": [{**good, "at": f"{good['at']}\n"}],
            "at_other_zone": [{**good, "at": "2026-12-28T21:38:16.123+08:00"}],
            "at_impossible": [{**good, "at": "2026-13-40T21:38:16.123+00:00"}],
            "at_type": [{**good, "at": 1}],
            "elapsed_negative": [{**good, "elapsed_seconds": -0.1}],
            "elapsed_over_deadline": [{**good, "elapsed_seconds": 60.1}],
            "elapsed_nan": [{**good, "elapsed_seconds": float("nan")}],
            "elapsed_bool": [{**good, "elapsed_seconds": True}],
            "elapsed_text": [{**good, "elapsed_seconds": secret}],
            "status_text": [{**good, "status": secret}],
            "status_bool": [{**good, "status": True}],
            "status_out_of_range": [{**good, "status": 600}],
            "status_zero_without_failure": [{**good, "status": 0}],
            "failure_with_status": [{**good, "transport_failed": True}],
            "failure_type": [{**good, "transport_failed": secret}],
        }
        for label, rows in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(ValueError) as caught:
                    proof(rows)
                self.assertEqual(
                    str(caught.exception), "live gate web_login_attempts record is malformed"
                )

    def test_a_malformed_attempt_record_never_verifies_or_leaks(self) -> None:
        from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

        base = self.fx.base
        login_url = f"{STAGING_WEB_PUBLIC_ORIGIN}{base.LOGIN_LANDING}"

        def smuggle(real: Any, *, attempts: list[dict[str, Any]], **kwargs: Any) -> None:
            real(attempts=attempts, **kwargs)
            attempts[-1]["path"] = "/login?code=smuggled-secret"

        receipt, marker_status, _edge = self._run_verify(
            gate_operator_responses=[base.response(307, location=login_url)],
            gate_login_responses=[base.response(200)],
            formal_gate_mutation=smuggle,
        )
        self.assertFalse(receipt.success)
        self.assertEqual(marker_status, "verification_failed")
        self.assertEqual(self._stage(receipt, "live_e2e_gate")["status"], "failed")
        self.assertIn("web_login_attempts record is malformed", json.dumps(receipt.errors))
        self.assertNotIn("smuggled-secret", json.dumps(receipt.to_dict()))

    def test_executor_scope_restores_single_layer_patches_in_lifo_and_enforces_real_no_redirect(
        self,
    ) -> None:
        import urllib.request
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle
        from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

        base = self.fx.base
        orig_web_url = self.fx.base.WEB_URL
        orig_username = self.fx.USERNAME
        orig_urlopen = urllib.request.urlopen
        orig_build_opener = urllib.request.build_opener
        orig_gcloud = lifecycle._live_gcloud

        class _SentinelOpener:
            def open(self, *_args: Any, **_kwargs: Any) -> Any:
                raise AssertionError("cached global _opener must never be called")

        login_url = f"{STAGING_WEB_PUBLIC_ORIGIN}{base.LOGIN_LANDING}"
        for opener_mode, sentinel in (("populated", _SentinelOpener()), ("empty", None)):
            with self.subTest(opener_mode=opener_mode):
                with patch.object(urllib.request, "_opener", sentinel):
                    # Normal exit restores every patched object and preserves _opener identity.
                    edge = self._edge(
                        self._app(),
                        public_web_origin=STAGING_WEB_PUBLIC_ORIGIN,
                        public_web_queues={
                            "/operator": [base.response(307, location=login_url)],
                            base.LOGIN_LANDING: [base.response(200)],
                        },
                    )
                    with self._executor_scope(edge, attach_admin_web=True):
                        self.assertEqual(self.fx.base.WEB_URL, STAGING_WEB_PUBLIC_ORIGIN)
                        self.assertEqual(self.fx.USERNAME, self.outputs["staging_admin_account"]["username"])
                        self.assertIsNotNone(edge.admin_web)
                        self.assertIsNot(urllib.request.urlopen, orig_urlopen)
                        self.assertIsNot(urllib.request.build_opener, orig_build_opener)
                        with urllib.request.urlopen(f"{STAGING_WEB_PUBLIC_ORIGIN}/operator", timeout=1.0) as resp:
                            self.assertEqual(resp.status, 200)
                        self.assertIs(urllib.request._opener, sentinel)
                    self.assertEqual(self.fx.base.WEB_URL, orig_web_url)
                    self.assertEqual(self.fx.USERNAME, orig_username)
                    self.assertIs(urllib.request.urlopen, orig_urlopen)
                    self.assertIs(urllib.request.build_opener, orig_build_opener)
                    self.assertIs(urllib.request._opener, sentinel)
                    self.assertIs(lifecycle._live_gcloud, orig_gcloud)

                    # Exception exit restores every patched object in LIFO order too.
                    edge_err = self._edge(
                        self._app(),
                        public_web_origin=STAGING_WEB_PUBLIC_ORIGIN,
                        public_web_queues={
                            "/operator": [base.response(307, location=login_url)],
                            base.LOGIN_LANDING: [base.response(200)],
                        },
                    )
                    with self.assertRaisesRegex(RuntimeError, "boom"):
                        with self._executor_scope(edge_err, attach_admin_web=True):
                            self.assertEqual(self.fx.base.WEB_URL, STAGING_WEB_PUBLIC_ORIGIN)
                            with urllib.request.urlopen(f"{STAGING_WEB_PUBLIC_ORIGIN}/operator", timeout=1.0) as resp:
                                self.assertEqual(resp.status, 200)
                            self.assertIs(urllib.request._opener, sentinel)
                            raise RuntimeError("boom")
                    self.assertEqual(self.fx.base.WEB_URL, orig_web_url)
                    self.assertEqual(self.fx.USERNAME, orig_username)
                    self.assertIs(urllib.request.urlopen, orig_urlopen)
                    self.assertIs(urllib.request.build_opener, orig_build_opener)
                    self.assertIs(urllib.request._opener, sentinel)
                    self.assertIs(lifecycle._live_gcloud, orig_gcloud)

        # End-to-end proof: replacing production _NoRedirect.redirect_request
        # with urllib's default causes the real opener to follow 307 and fail.
        no_redirect = lifecycle._live_e2e_gate()._NoRedirect
        orig_redirect_request = no_redirect.redirect_request
        with patch.object(
            no_redirect,
            "redirect_request",
            urllib.request.HTTPRedirectHandler.redirect_request,
        ):
            receipt, marker_status, _edge = self._run_verify(
                gate_operator_responses=[base.response(307, location=login_url)],
                gate_login_responses=[base.response(200)],
            )
        self.assertIs(no_redirect.redirect_request, orig_redirect_request)
        self.assertFalse(receipt.success)
        self.assertEqual(marker_status, "verification_failed")
        self.assertTrue(
            any("operator status=200 (expected redirect to /login)" in err for err in receipt.errors),
            receipt.errors,
        )

    def test_formal_gate_only_probe_mutations_are_named_by_stage_method_path_and_header(self) -> None:
        from product_ops.deployment.staging_lifecycle import STAGING_WEB_PUBLIC_ORIGIN

        base = self.fx.base
        login_url = f"{STAGING_WEB_PUBLIC_ORIGIN}{base.LOGIN_LANDING}"
        preflight_probes = [
            ("web_custom_domain", "GET", "/operator", 307, login_url),
            ("web_custom_domain", "GET", base.LOGIN_LANDING, 200, ""),
        ]
        expected = [
            *preflight_probes,
            ("live_e2e_gate", "GET", "/operator", 307, login_url),
            ("live_e2e_gate", "GET", base.LOGIN_LANDING, 200, ""),
        ]

        def extra_request(path: str, headers: Mapping[str, str]) -> Any:
            def mutate(real: Any, *, http: Any, **kwargs: Any) -> None:
                real(http=http, **kwargs)
                http.request(
                    "GET", path, authenticated=False, headers=headers, follow_redirects=False
                )

            return mutate

        def credentials_on_original_probes(extra: Mapping[str, Any]) -> Any:
            class _Credentialed:
                def __init__(self, http: Any) -> None:
                    self._http = http

                def request(self, method: str, path: str, **kwargs: Any) -> Any:
                    return self._http.request(method, path, **{**kwargs, **extra})

            def mutate(real: Any, *, http: Any, **kwargs: Any) -> None:
                real(http=_Credentialed(http), **kwargs)

            return mutate

        cookie = {"cookie": f"{self.fx.SESSION_COOKIE}={self.fx.SESSION_VALUE}"}
        credentialed = "public login probe sent credentials: stage=live_e2e_gate GET "
        unexpected = "unexpected extra public login probe: stage=live_e2e_gate GET "
        cases = (
            (
                "extra_session_read_with_cookie",
                extra_request("/auth/session", cookie),
                f"{credentialed}/auth/session credential_headers=['cookie']",
            ),
            (
                "extra_anonymous_session_read",
                extra_request("/auth/session", {}),
                f"{unexpected}/auth/session credential_headers=[]",
            ),
            (
                "extra_anonymous_operator",
                extra_request("/operator", {}),
                f"{unexpected}/operator credential_headers=[]",
            ),
            (
                "extra_operator_with_cookie",
                extra_request("/operator", cookie),
                f"{credentialed}/operator credential_headers=['cookie']",
            ),
            (
                "original_probe_with_cookie",
                credentials_on_original_probes({"headers": cookie}),
                f"{credentialed}/operator credential_headers=['cookie']",
            ),
            (
                "original_probe_with_app_identity",
                credentials_on_original_probes({"authenticated": True}),
                f"{credentialed}/operator credential_headers=['authorization', 'x-operator-role'",
            ),
            (
                "original_probe_with_transport_identity",
                credentials_on_original_probes(
                    {"headers": {"x-serverless-authorization": "Bearer probe-leak"}}
                ),
                f"{credentialed}/operator credential_headers=['x-serverless-authorization']",
            ),
        )
        for label, mutation, message in cases:
            with self.subTest(case=label):
                receipt, _status, edge = self._run_verify(
                    gate_operator_responses=[base.response(307, location=login_url)],
                    gate_login_responses=[base.response(200)],
                    formal_gate_mutation=mutation,
                )
                # Both earlier stages passed untouched; only the formal gate moved.
                for stage in ("api_web_authenticated_smoke", "web_custom_domain"):
                    self.assertEqual(self._stage(receipt, stage)["status"], "passed")
                before_gate = [c for c in edge.public_web_calls if c.stage != "live_e2e_gate"]
                self.assertEqual(
                    [(c.stage, c.method, c.path, c.status, c.location) for c in before_gate],
                    preflight_probes,
                )
                self.assertEqual({c.credential_headers for c in before_gate}, {()})
                with self.assertRaises(AssertionError) as caught:
                    self._assert_web_probe_exchanges(edge, expected_public_probes=expected)
                self.assertIn(message, str(caught.exception))
                self.assertNotIn(self.fx.SESSION_VALUE, str(caught.exception))


class StagingRecoveryPersistenceTests(unittest.TestCase):
    def test_receipts_pin_each_sidecar_and_refuse_mismatched_bytes(self) -> None:
        import hashlib
        import subprocess
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        candidate = "123456789abc" + "d" * 28
        release_id = f"odp-{candidate[:12]}"
        identity = {"release_id": release_id, "candidate_sha": candidate, "manifest_digest": "sha256:" + "a" * 64}
        bundle = f"gs://staging-recovery/oday-plus/ephemeral-staging/{release_id}/bundle"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, tfvars, inventory = lifecycle._terraform_state_paths(release_id, root)
            marker = lifecycle._lifecycle_state_path(release_id, root)
            outputs = root / "outputs.json"
            tfvars.write_text(json.dumps(identity), encoding="utf-8")
            marker.write_text(json.dumps({"release_id": release_id, "status": "created"}), encoding="utf-8")
            for file in (inventory, outputs):
                file.write_text(f"private fixture for {file.name}\n", encoding="utf-8")
            published: dict[str, bytes] = {}
            writes: list[str] = []
            calls: list[str] = []

            def gcloud(args: list[str], **_: Any) -> str:
                if args[:2] == ["storage", "cp"]:
                    self.assertEqual(args[2], "--no-clobber")
                    source, uri = args[3:]
                    if uri not in published:
                        published[uri] = Path(source).read_bytes()
                        writes.append(uri)
                    return ""
                self.assertEqual(args[:3], ["storage", "objects", "describe"])
                self.assertIn(args[3], published)
                return "123"

            def cat(args: list[str], **_: Any) -> Any:
                self.assertEqual(args[:3], ["gcloud", "storage", "cat"])
                uri = args[3]
                self.assertTrue(uri.endswith("#123"))
                calls.append(uri)
                return subprocess.CompletedProcess(args, 0, published[uri.removesuffix("#123")], b"")

            create = root / "create.json"
            final = root / "final.json"
            with patch.object(lifecycle, "_live_gcloud", side_effect=gcloud), patch.object(
                lifecycle.subprocess, "run", side_effect=cat
            ):
                lifecycle.persist_staging_recovery(
                    **identity, state_dir=root, bundle_uri=bundle, receipt_path=create,
                    outputs_path=outputs, run_attempt="1234-2",
                )
                # A rerun after an interrupted readback must read the same
                # generation of every object and never attempt an overwrite.
                create.unlink()
                lifecycle.persist_staging_recovery(
                    **identity, state_dir=root, bundle_uri=bundle, receipt_path=create,
                    outputs_path=outputs, run_attempt="1234-2",
                )
                self.assertEqual(len(writes), 4)
                self.assertEqual(len(calls), 8)
                outputs.write_text("different bytes", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "failed SHA-256 readback"):
                    lifecycle.persist_staging_recovery(
                        **identity, state_dir=root, bundle_uri=bundle, receipt_path=root / "retry.json",
                        outputs_path=outputs, run_attempt="1234-2",
                    )
                self.assertFalse((root / "retry.json").exists())
                self.assertEqual(len(writes), 4)
                marker.write_text(json.dumps({"release_id": release_id, "status": "verified"}), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "belongs to a different release or attempt"):
                    lifecycle.persist_staging_recovery(
                        **identity, state_dir=root, bundle_uri=bundle, receipt_path=final,
                        create_receipt_path=create, run_attempt="1234-1",
                    )
                lifecycle.persist_staging_recovery(
                    **identity, state_dir=root, bundle_uri=bundle, receipt_path=final,
                    create_receipt_path=create, run_attempt="1234-2",
                )

            create_rows = json.loads(create.read_text())["objects"]
            final_receipt = json.loads(final.read_text())
            final_rows = final_receipt["objects"]
            self.assertEqual(final_receipt["candidate_sha"], candidate)
            self.assertEqual(final_receipt["manifest_digest"], identity["manifest_digest"])
            self.assertEqual(final_receipt["status"], "verified")
            initial = next(row for row in create_rows if row["object_uri"].endswith(f"/{marker.name}"))
            self.assertEqual(
                final_receipt["initial_lifecycle"],
                {key: initial[key] for key in ("object_uri", "generation", "content_sha256")},
            )
            self.assertEqual(len(create_rows), 4)
            self.assertEqual(len(final_rows), 1)
            self.assertIn(f"/hold-1234-2-{marker.name}", final_rows[0]["object_uri"])
            for row in create_rows + final_rows:
                uri = row["object_uri"]
                self.assertIn(f"{uri}#{row['generation']}", calls)
                self.assertEqual(row["content_sha256"], hashlib.sha256(published[uri]).hexdigest())
            self.assertNotIn("private fixture", create.read_text())

            create.unlink()
            with patch.object(lifecycle, "_live_gcloud", side_effect=AssertionError("must not write")):
                with self.assertRaisesRegex(ValueError, "requires its create receipt"):
                    lifecycle.persist_staging_recovery(
                        **identity, state_dir=root, bundle_uri=bundle, receipt_path=final,
                        create_receipt_path=create, run_attempt="1234-3",
                    )
            marker.write_text(json.dumps({"release_id": release_id, "status": "held"}), encoding="utf-8")
            with patch.object(lifecycle, "_live_gcloud", side_effect=gcloud), patch.object(
                lifecycle.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"wrong", b"")
            ), self.assertRaisesRegex(RuntimeError, "failed SHA-256 readback"):
                lifecycle.persist_staging_recovery(
                    **identity, state_dir=root, bundle_uri=bundle, receipt_path=final,
                    create_receipt_path=create, run_attempt="1234-3",
                )
            self.assertFalse(final.exists(), "failed reads cannot leave a stale success receipt")


class StagingWebNegDetachBeforeDestroyTests(unittest.TestCase):
    """Cleanup detaches the release's NEG before terraform destroy deletes it."""

    release_id = "odp-detach-001"

    def _executor(self, state_root: Path, tfvars: Mapping[str, Any]) -> Any:
        from product_ops.deployment.staging_lifecycle import _terraform_state_paths

        state_p, vars_p, inv_p = _terraform_state_paths(self.release_id, state_root)
        state_p.write_text('{"live": "terraform state"}', encoding="utf-8")
        vars_p.write_text(json.dumps(dict(tfvars)), encoding="utf-8")
        inv_p.write_text("[]", encoding="utf-8")
        return make_terraform_deletion_executor(
            self.release_id, module_dir=MODULE_DIR, state_dir=state_root, terraform_bin="/bin/true", initialize=False
        )

    def test_detach_runs_before_destroy(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        neg = get_ephemeral_resource_names(self.release_id, _FakeStagingLoadBalancer.PROJECT)["web_neg"]
        cloud = _FakeStagingLoadBalancer(groups=[_FakeStagingLoadBalancer.neg_url(neg)])
        order: list[str] = []
        real_run = lifecycle._run_terraform

        def terraform(**kwargs: Any) -> Any:
            order.append(f"terraform {kwargs['arguments'][0]}")
            return real_run(**kwargs)

        def gcloud(args: Sequence[str], **kwargs: Any) -> str:
            order.append(" ".join(args[:3]))
            return cloud(args, **kwargs)

        with tempfile.TemporaryDirectory() as tmpdir:
            execute = self._executor(
                Path(tmpdir),
                {"release_id": self.release_id, "project_id": cloud.PROJECT, "region": cloud.REGION},
            )
            with patch.object(lifecycle, "_live_gcloud", side_effect=gcloud), \
                    patch.object(lifecycle, "_run_terraform", side_effect=terraform):
                self.assertTrue(execute({}))
        self.assertEqual(cloud.groups, [])
        self.assertEqual(
            order,
            [
                "compute backend-services list",
                "compute backend-services remove-backend",
                "compute backend-services list",
                "terraform destroy",
            ],
        )

    def test_tfvars_without_project_or_region_refuse_destroy(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment import staging_lifecycle as lifecycle

        with tempfile.TemporaryDirectory() as tmpdir:
            execute = self._executor(Path(tmpdir), {"release_id": self.release_id})
            with patch.object(lifecycle, "_live_gcloud") as cloud, patch.object(lifecycle, "_run_terraform") as tf:
                with self.assertRaisesRegex(RuntimeError, "cannot be detached"):
                    execute({})
        cloud.assert_not_called()
        tf.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class _FakeRestoreCloudSql:
    """A small simulated Cloud SQL behind the executor's ``_live_gcloud`` seam.

    Each instance holds the synthetic fixture state that real SQL would see;
    backups snapshot A, a restore copies the snapshot into B, and a CSV export
    computes its row from the instance it actually ran on. Faults are opt-in.
    """

    def __init__(self, project_id: str, source: str, target: str) -> None:
        import copy

        self.copy = copy
        self.project_id = project_id
        self.source = source
        self.target = target
        self.listed = ["oday-staging-pg", source, target]
        self.instances: dict[str, dict[str, Any]] = {
            name: {
                "name": name,
                "project": project_id,
                "region": "asia-east1",
                "state": "RUNNABLE",
                "instanceType": "CLOUD_SQL_INSTANCE",
                "databaseVersion": "POSTGRES_16",
                "createTime": "2026-12-01T02:00:00.000Z",
                "settings": {
                    "tier": "db-custom-4-15360",
                    "availabilityType": "ZONAL",
                    "dataDiskSizeGb": "100",
                    "storageAutoResize": False,
                    "edition": "ENTERPRISE",
                    "deletionProtectionEnabled": False,
                    "retainBackupsOnDelete": False,
                    "backupConfiguration": {"enabled": False, "pointInTimeRecoveryEnabled": False},
                },
            }
            for name in (source, target)
        }
        self.data: dict[str, dict[str, Any]] = {source: {}, target: {}}
        self.objects: dict[str, str] = {}
        self.backups: dict[str, dict[str, Any]] = {}
        self.operations: dict[str, dict[str, Any]] = {}
        self.calls: list[list[str]] = []
        # Faults.
        self.operation_overrides: dict[str, dict[str, Any]] = {}
        self.export_reads_from: dict[str, str] = {}
        self.target_corruption: dict[str, Any] = {}
        self.blank_output_for: set[str] = set()
        self.blank_counts_for: set[str] = set()
        self.exit_status_for: dict[str, int] = {}
        self.timeout_for: set[str] = set()

    @staticmethod
    def flag(argv: Sequence[str], name: str) -> str:
        prefix = f"--{name}="
        return next(arg[len(prefix):] for arg in argv if arg.startswith(prefix))

    def _operation(self, key: str, operation_type: str, target: str, **extra: Any) -> str:
        name = f"op-{len(self.operations) + 1:04d}"
        record = {
            "name": name,
            "status": "DONE",
            "operationType": operation_type,
            "targetId": target,
            "targetProject": self.project_id,
            **extra,
        }
        record.update(self.operation_overrides.get(key, {}))
        self.operations[name] = record
        return name

    def _fail(self, key: str, argv: Sequence[str]) -> None:
        import subprocess

        from product_ops.deployment.staging_lifecycle import GcloudExitError

        if key in self.exit_status_for:
            raise GcloudExitError(
                f"gcloud {' '.join(argv[:4])} failed with exit status {self.exit_status_for[key]}",
                returncode=self.exit_status_for[key],
            )
        if key in self.timeout_for:
            raise subprocess.TimeoutExpired(cmd=list(argv), timeout=1)

    def _csv(self, instance: str, query: str) -> str:
        import hashlib

        state = self.data[instance]
        marker = re.search(r"WHERE marker = '([^']+)'", query).group(1)
        rows = [
            (row, state["marker"], hashlib.sha256(f"{state['marker']}:{row}".encode()).hexdigest())
            for row in range(1, state["rows"] + 1)
        ]
        if state.get("diverged"):
            rows.append((state["rows"] + 1, state["marker"], "written-after-backup"))
        if state.get("payload_tampered"):
            rows[0] = (rows[0][0], rows[0][1], "tampered")
        material = ",".join(f"{row}:{row_marker}:{payload}" for row, row_marker, payload in rows)
        marker_rows = sum(1 for _, row_marker, _ in rows if row_marker == marker)
        checksum = hashlib.sha256(material.encode()).hexdigest()
        return f"{state['database']},{state['revision']},{marker_rows},{len(rows)},{checksum}"

    def __call__(self, argv: Sequence[str], **kwargs: Any) -> str:
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "iam":
            return argv[3]
        if argv[:2] == ["storage", "cp"]:
            self.objects[argv[3]] = Path(argv[2]).read_text(encoding="utf-8")
            return ""
        if argv[:2] == ["storage", "cat"]:
            role = "target" if "/target_readback-" in argv[2] else "source"
            self._fail(f"cat_{role}", argv)
            body = "" if role in self.blank_output_for else self.objects[argv[2]]
            # The real helper's output modes: exact bytes, stripped, or none.
            if kwargs.get("raw_output"):
                return body
            return body.strip() if kwargs.get("capture_output") else ""
        if argv[:2] == ["storage", "rm"]:
            return ""
        if argv[:3] == ["sql", "instances", "list"]:
            return "\n".join(self.listed)
        if argv[:3] == ["sql", "instances", "describe"]:
            if argv[3] not in self.instances:
                from product_ops.deployment.staging_lifecycle import GcloudExitError

                raise GcloudExitError("gcloud sql instances describe failed with exit status 1", returncode=1)
            return json.dumps(self.instances[argv[3]])
        if argv[:3] == ["sql", "operations", "wait"]:
            return ""
        if argv[:3] == ["sql", "operations", "describe"]:
            return json.dumps(self.operations[argv[3]])
        if argv[:3] in (["sql", "export", "sql"], ["sql", "import", "sql"]) and argv[3] == "oday-staging-pg":
            return ""  # The unchanged same-database drill.
        if argv[:3] == ["sql", "databases", "create"]:
            instance = self.flag(argv, "instance")
            self.data[instance] = {"database": argv[3], "rows": 0, "revision": "", "marker": ""}
            return self._operation("create_database", "CREATE_DATABASE", instance)
        if argv[:3] == ["sql", "import", "sql"]:
            instance, sql = argv[3], self.objects[argv[4]]
            state = self.data[instance]
            if "CREATE TABLE alembic_version" in sql:
                state["revision"] = re.search(r"VALUES \('([^']+)'\)", sql).group(1)
                state["marker"] = re.search(r"SELECT g, '([^']+)'", sql).group(1)
                state["rows"] = int(re.search(r"generate_series\(1, (\d+)\)", sql).group(1))
                return self._operation("seed_fixture", "IMPORT", instance)
            state["diverged"] = True
            return self._operation("diverge_source", "IMPORT", instance)
        if argv[:3] == ["sql", "backups", "create"]:
            instance = self.flag(argv, "instance")
            backup_id = str(1700000000000 + len(self.backups))
            self.backups[backup_id] = self.copy.deepcopy(self.data[instance])
            return self._operation(
                "backup", "BACKUP_VOLUME", instance, backupContext={"backupId": backup_id, "kind": "sql#backupContext"}
            )
        if argv[:3] == ["sql", "backups", "restore"]:
            target = self.flag(argv, "restore-instance")
            self.data[target] = {**self.copy.deepcopy(self.backups[argv[3]]), **self.target_corruption}
            return self._operation("restore", "RESTORE_VOLUME", target)
        if argv[:3] == ["sql", "export", "csv"]:
            instance = argv[3]
            role = "target" if instance == self.target else "source"
            self._fail(f"export_{role}", argv)
            query = self.flag(argv, "query")
            ran_on = self.export_reads_from.get(role, instance)
            csv_row = self._csv(ran_on, query)
            if role in self.blank_counts_for:
                parts = csv_row.split(",")
                csv_row = ",".join([parts[0], parts[1], "", "", parts[4]])
            # Cloud SQL CSV exports end every row with a newline.
            self.objects[argv[4]] = csv_row + "\n"
            return self._operation(f"{role}_readback", "EXPORT", instance)
        if argv[:3] == ["sql", "instances", "delete"]:
            self.instances.pop(argv[3], None)
            return ""
        if argv[:3] == ["sql", "backups", "delete"]:
            return ""
        raise AssertionError(f"unexpected gcloud call {argv}")

    def mutations(self) -> list[list[str]]:
        return [
            argv for argv in self.calls
            if argv[0] == "sql" and argv[1:3] not in (
                ["instances", "list"], ["instances", "describe"], ["operations", "wait"], ["operations", "describe"],
            ) and "oday-staging-pg" not in argv
        ]


class StagingRestoreRehearsalABTests(unittest.TestCase):
    """#1783 W3: isolated A->B restore proof inside backup_restore_drill."""

    revision = "a1b2c3d4e5f6"
    _valid_outputs = EphemeralStagingVerificationAndHoldTests._valid_outputs

    def setUp(self) -> None:
        from product_ops.deployment.staging_lifecycle import restore_rehearsal_ab_instances

        self.release_id = "odp-20260824-001"
        self.candidate_sha = "a" * 40
        self.manifest_digest = "sha256:" + "b" * 64
        self.project_id = "oday-staging-proj"
        self.now = datetime(2026, 8, 27, 6, 0, 0, tzinfo=UTC)
        self.source, self.target = restore_rehearsal_ab_instances(self.release_id)
        self.cloud = _FakeRestoreCloudSql(self.project_id, self.source, self.target)
        self.context = {
            "release_id": self.release_id,
            "candidate_sha": self.candidate_sha,
            "manifest_digest": self.manifest_digest,
        }

    def run_drill(self, *, revision: str | None = None, context: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        outputs = self._valid_outputs()
        with patch("product_ops.deployment.staging_lifecycle._live_gcloud", side_effect=self.cloud):
            executor = make_live_rehearsal_executor(
                outputs,
                project_id=self.project_id,
                region="asia-east1",
                operator_identity=outputs["staging_runtime_service_account"],
                cloud_sql_instance=f"{self.project_id}:asia-east1:oday-staging-pg",
                restore_ab_alembic_revision=self.revision if revision is None else revision,
            )
            return executor("backup_restore_drill", self.context if context is None else context)

    def assert_failed(self, result: Mapping[str, Any], fragment: str) -> Mapping[str, Any]:
        self.assertFalse(result["success"], result.get("detail"))
        self.assertEqual(result["status"], "failed")
        self.assertIn(fragment, result["detail"])
        proof = result["restore_ab"]
        self.assertEqual(proof["status"], "failed")
        self.assertNotIn("binding_sha256", proof)
        return proof

    def test_instance_names_are_release_bound_and_distinct(self) -> None:
        from product_ops.deployment.staging_lifecycle import restore_rehearsal_ab_instances

        self.assertEqual(self.source, f"oday-rst-{compute_release_hash(self.release_id)}-a")
        self.assertEqual(self.target, f"oday-rst-{compute_release_hash(self.release_id)}-b")
        self.assertNotIn(self.source, restore_rehearsal_ab_instances("odp-20260824-002"))

    def test_a_to_b_restore_passes_with_real_sql_on_b_bound_to_every_id(self) -> None:
        import hashlib

        from product_ops.deployment.staging_lifecycle import (
            restore_ab_expected,
            restore_ab_readback_sql,
        )

        result = self.run_drill()

        self.assertTrue(result["success"], result.get("detail"))
        # The existing same-database drill still ran first, unchanged.
        self.assertEqual(result["restore"], "succeeded")
        self.assertIn("/database.sql", result["backup_uri"])
        proof = result["restore_ab"]
        self.assertEqual(proof["status"], "verified")
        self.assertEqual(
            [entry["step"] for entry in proof["operations"]],
            ["create_database", "seed_fixture", "source_readback", "backup", "diverge_source", "restore", "target_readback"],
        )
        self.assertTrue(all(entry["status"] == "DONE" for entry in proof["operations"]))
        self.assertEqual((proof["source_instance"], proof["target_instance"]), (self.source, self.target))
        self.assertEqual((proof["candidate_sha"], proof["manifest_digest"]), (self.candidate_sha, self.manifest_digest))
        expected = restore_ab_expected(proof["marker"], self.revision)
        sql_sha = hashlib.sha256(restore_ab_readback_sql(proof["marker"]).encode()).hexdigest()
        for role, instance in (("source", self.source), ("target", self.target)):
            readback = proof[f"{role}_readback"]
            self.assertEqual(readback["instance"], instance)
            self.assertEqual(readback["exit_code"], 0)
            self.assertFalse(readback["timed_out"])
            self.assertEqual(readback["timeout_seconds"], 600)
            self.assertEqual(readback["sql_sha256"], sql_sha)
            # The hash is of the exact stored object, trailing newline included.
            stored = self.cloud.objects[readback["output_uri"]]
            self.assertTrue(stored.endswith("\n"))
            self.assertEqual(readback["output_sha256"], hashlib.sha256(stored.encode()).hexdigest())
            self.assertTrue(readback["started_at"].endswith("Z") and readback["ended_at"].endswith("Z"))
            self.assertEqual({key: readback["result"][key] for key in expected}, expected)
        # The restore came from A's on-demand backup into B, nothing else.
        restore_argv = next(argv for argv in self.cloud.calls if argv[1:3] == ["backups", "restore"])
        self.assertEqual(restore_argv[3], proof["backup_id"])
        self.assertIn(f"--restore-instance={self.target}", restore_argv)
        self.assertIn(f"--backup-instance={self.source}", restore_argv)
        self.assertEqual(
            proof["cleanup"],
            [
                {"kind": "sql_backup", "instance": self.source, "backup_id": proof["backup_id"]},
                {"kind": "sql_instance", "name": self.source, "create_time": "2026-12-01T02:00:00.000Z"},
                {"kind": "sql_instance", "name": self.target, "create_time": "2026-12-01T02:00:00.000Z"},
            ],
        )
        self.assertRegex(proof["binding_sha256"], r"^[0-9a-f]{64}$")
        # No mutation outside A/B (the staging instance only for its own drill).
        for argv in self.cloud.mutations():
            self.assertTrue(
                any(name in " ".join(argv) for name in (self.source, self.target)), argv
            )

    def test_without_the_ab_revision_the_same_database_drill_is_unchanged(self) -> None:
        result = self.run_drill(revision="")

        self.assertEqual(
            result,
            {
                "success": True,
                "backup_uri": f"gs://{self._valid_outputs()['staging_data_bucket']}/rehearsal/{self.release_id}/database.sql",
                "restore": "succeeded",
                "secret_values_redacted": True,
            },
        )
        self.assertFalse(self.cloud.mutations())
        self.assertFalse([argv for argv in self.cloud.calls if argv[1:3] == ["instances", "list"]])

    def test_malformed_revision_is_refused_before_any_call(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import make_live_rehearsal_executor

        outputs = self._valid_outputs()
        with patch("product_ops.deployment.staging_lifecycle._live_gcloud") as cloud:
            with self.assertRaisesRegex(ValueError, "Alembic revision"):
                make_live_rehearsal_executor(
                    outputs,
                    project_id=self.project_id,
                    region="asia-east1",
                    operator_identity=outputs["staging_runtime_service_account"],
                    cloud_sql_instance=f"{self.project_id}:asia-east1:oday-staging-pg",
                    restore_ab_alembic_revision="x'; DROP TABLE t; --",
                )
            cloud.assert_not_called()

    def test_operation_done_but_zero_sql_output_fails(self) -> None:
        self.cloud.blank_output_for.add("target")
        proof = self.assert_failed(self.run_drill(), "target_readback: SQL returned 0 rows")
        self.assertEqual(proof["target_readback"]["output_sha256"], "")

    def test_restore_done_with_no_sql_executed_on_b_fails(self) -> None:
        from product_ops.deployment.staging_lifecycle import restore_ab_proof_errors

        self.assertTrue(self.run_drill()["success"])
        proof = dict(self.run_drill()["restore_ab"])
        del proof["target_readback"]
        proof["operations"] = [entry for entry in proof["operations"] if entry["step"] != "target_readback"]
        errors = restore_ab_proof_errors(
            proof, release_id=self.release_id, project_id=self.project_id, alembic_revision=self.revision
        )
        self.assertIn("target_readback: no SQL was executed", errors)
        self.assertIn("target_readback: expected exactly one operation readback, found 0", errors)

    def test_empty_counts_fail(self) -> None:
        self.cloud.blank_counts_for.add("target")
        proof = self.assert_failed(self.run_drill(), "target_readback: marker_rows is empty")
        self.assertIn("target_readback: row_count is empty", self.run_drill()["detail"])
        self.assertIsNone(proof["target_readback"]["result"]["row_count"])

    def test_query_that_ran_against_a_fails(self) -> None:
        # The export operation itself reports A as its target.
        self.cloud.operation_overrides["target_readback"] = {"targetId": self.source}
        self.assert_failed(self.run_drill(), f"on {self.source}; expected DONE/EXPORT on {self.target}")
        # Or B's "result" is really A's live data: A has the post-backup row.
        self.cloud = _FakeRestoreCloudSql(self.project_id, self.source, self.target)
        self.cloud.export_reads_from["target"] = self.source
        self.assert_failed(self.run_drill(), "target_readback: row_count is 65, expected 64")

    def test_non_zero_exit_fails_with_the_real_exit_code(self) -> None:
        self.cloud.exit_status_for["export_target"] = 3
        proof = self.assert_failed(self.run_drill(), "exit status 3")
        self.assertEqual(proof["target_readback"]["exit_code"], 3)
        self.assertNotIn("output_sha256", proof["target_readback"])

    def test_timeout_fails(self) -> None:
        self.cloud.timeout_for.add("cat_target")
        proof = self.assert_failed(self.run_drill(), "TimeoutExpired")
        self.assertTrue(proof["target_readback"]["timed_out"])

    def test_missing_hashes_fail(self) -> None:
        from product_ops.deployment.staging_lifecycle import restore_ab_proof_errors

        passed = self.run_drill()["restore_ab"]
        for field, message in (
            ("output_sha256", "target_readback: SQL output hash is missing"),
            ("sql_sha256", "target_readback: SQL hash is missing or is not the readback SQL"),
        ):
            proof = json.loads(json.dumps(passed))
            del proof["target_readback"][field]
            self.assertIn(
                message,
                restore_ab_proof_errors(
                    proof, release_id=self.release_id, project_id=self.project_id, alembic_revision=self.revision
                ),
            )

    def test_marker_checksum_and_revision_mismatches_fail(self) -> None:
        for corruption, message in (
            ({"marker": "odp-rst-00000000-0000000000000000"}, "target_readback: marker_rows is"),
            ({"payload_tampered": True}, "target_readback: checksum is"),
            ({"revision": "f0f0f0f0f0f0"}, "target_readback: alembic_revision is 'f0f0f0f0f0f0'"),
            ({"database": "postgres"}, "target_readback: database is 'postgres'"),
        ):
            with self.subTest(corruption=corruption):
                self.cloud = _FakeRestoreCloudSql(self.project_id, self.source, self.target)
                self.cloud.target_corruption = corruption
                self.assert_failed(self.run_drill(), message)

    def test_operation_readback_not_done_or_errored_fails(self) -> None:
        for override, message in (
            ({"status": "RUNNING"}, "restore: operation op-0006 reads back RUNNING/RESTORE_VOLUME"),
            ({"error": {"errors": [{"code": "X"}]}}, "with an error"),
            ({"targetProject": "oday-prod"}, "expected DONE/RESTORE_VOLUME"),
        ):
            with self.subTest(override=override):
                self.cloud = _FakeRestoreCloudSql(self.project_id, self.source, self.target)
                self.cloud.operation_overrides["restore"] = override
                proof = self.assert_failed(self.run_drill(), message)
                self.assertNotIn("target_readback", proof)

    def test_proof_without_manifest_binding_fails(self) -> None:
        self.assert_failed(self.run_drill(context={"candidate_sha": self.candidate_sha}), "manifest digest")
        self.assertFalse(self.cloud.mutations())

    def test_instance_envelope_violations_fail_before_any_mutation(self) -> None:
        cases: list[tuple[str, dict[str, Any], str]] = [
            ("availabilityType", {"settings.availabilityType": "REGIONAL"}, "only ZONAL"),
            ("tier", {"settings.tier": "db-custom-8-30720"}, "exceeds 4 vCPU"),
            ("memory", {"settings.tier": "db-custom-4-16384"}, "exceeds 4 vCPU"),
            ("shared", {"settings.tier": "db-perf-optimized-N-8"}, "not a db-custom"),
            ("disk", {"settings.dataDiskSizeGb": "200"}, "at most 100 GB"),
            ("autoresize", {"settings.storageAutoResize": True, "settings.storageAutoResizeLimit": "0"}, "auto-resize"),
            ("replica", {"replicaNames": ["oday-rst-replica"]}, "replicas are not allowed"),
            ("read replica", {"instanceType": "READ_REPLICA_INSTANCE"}, "replicas are not allowed"),
            ("protection", {"settings.deletionProtectionEnabled": True}, "deletion protection"),
            ("final backup", {"settings.finalBackupConfig": {"enabled": True, "retentionDays": 30}}, "final backup"),
            ("retained backups", {"settings.retainBackupsOnDelete": True}, "retainBackupsOnDelete"),
            ("automated backups", {"settings.backupConfiguration.enabled": True}, "automated backups/PITR"),
            (
                "pitr",
                {"settings.backupConfiguration.pointInTimeRecoveryEnabled": True},
                "automated backups/PITR",
            ),
            ("plus", {"settings.edition": "ENTERPRISE_PLUS"}, "only ENTERPRISE"),
            ("project", {"project": "odayplus-prod-20260826"}, "project is"),
            ("stopped", {"state": "STOPPED"}, "expected 'RUNNABLE'"),
        ]
        for label, changes, message in cases:
            for role in ("source", "target"):
                with self.subTest(case=label, role=role):
                    self.cloud = _FakeRestoreCloudSql(self.project_id, self.source, self.target)
                    payload = self.cloud.instances[self.source if role == "source" else self.target]
                    for path, value in changes.items():
                        holder = payload
                        *parents, leaf = path.split(".")
                        for parent in parents:
                            holder = holder[parent]
                        holder[leaf] = value
                    self.assert_failed(self.run_drill(), message)
                    self.assertFalse(self.cloud.mutations())

    def test_more_than_two_rehearsal_instances_fail_before_any_mutation(self) -> None:
        from product_ops.deployment.staging_lifecycle import restore_rehearsal_ab_instances

        self.cloud.listed.append(restore_rehearsal_ab_instances("odp-20260824-002")[0])
        self.assert_failed(self.run_drill(), "at most the two A/B instances")
        self.assertFalse(self.cloud.mutations())

    def test_verify_receipt_carries_the_ab_proof_and_failure(self) -> None:
        from product_ops.deployment.staging_lifecycle import verify_ephemeral_staging

        passed = self.run_drill()
        self.cloud = _FakeRestoreCloudSql(self.project_id, self.source, self.target)
        self.cloud.target_corruption = {"payload_tampered": True}
        failed = self.run_drill()
        for result, success in ((passed, True), (failed, False)):
            receipt = verify_ephemeral_staging(
                release_id=self.release_id,
                candidate_sha=self.candidate_sha,
                manifest_digest=self.manifest_digest,
                project_id=self.project_id,
                dry_run=True,
                stage_executor=lambda stage, _context, result=result: (
                    result if stage == "backup_restore_drill" else {"success": True}
                ),
                now=self.now,
            )
            self.assertEqual(receipt.success, success)
            stage = next(item for item in receipt.resources if item["stage"] == "backup_restore_drill")
            self.assertEqual(stage["success"], success)
            self.assertEqual(stage["proof"]["restore_ab"], result["restore_ab"])

    def _verify_receipt(self, proof: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "action": "verify",
            "release_id": self.release_id,
            "candidate_sha": self.candidate_sha,
            "manifest_digest_prefix": "b" * 16,
            "resources": [
                {"stage": "db_expand_migration", "proof": {}},
                {"stage": "backup_restore_drill", "proof": {"restore_ab": proof}},
            ],
        }

    def run_cleanup(self, receipt: Mapping[str, Any], *, dry_run: bool, release_id: str | None = None) -> Any:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import cleanup_restore_rehearsal_ab

        with patch("product_ops.deployment.staging_lifecycle._live_gcloud", side_effect=self.cloud):
            return cleanup_restore_rehearsal_ab(
                receipt,
                release_id=release_id or self.release_id,
                project_id=self.project_id,
                dry_run=dry_run,
                now=self.now,
            )

    def test_cleanup_deletes_exactly_the_backup_then_the_two_instances(self) -> None:
        proof = self.run_drill()["restore_ab"]
        self.cloud.calls.clear()
        planned = self.run_cleanup(self._verify_receipt(proof), dry_run=True)
        self.assertTrue(planned.success, planned.errors)
        self.assertEqual([item["status"] for item in planned.resources], ["planned"] * 3)
        self.assertFalse(self.cloud.calls)

        receipt = self.run_cleanup(self._verify_receipt(proof), dry_run=False)
        self.assertTrue(receipt.success, receipt.errors)
        self.assertEqual(
            [argv[:4] for argv in self.cloud.calls],
            [
                # Both creation identities are read back before the first deletion.
                ["sql", "instances", "describe", self.source],
                ["sql", "instances", "describe", self.target],
                ["sql", "backups", "delete", proof["backup_id"]],
                ["sql", "instances", "delete", self.source],
                ["sql", "instances", "delete", self.target],
            ],
        )
        self.assertIn(f"--instance={self.source}", self.cloud.calls[2])
        self.assertEqual(receipt.metadata["allowlist"], [self.source, self.target])

    def test_cleanup_refuses_any_name_outside_the_exact_allowlist(self) -> None:
        from product_ops.deployment.staging_lifecycle import restore_rehearsal_ab_instances

        passed = self.run_drill()["restore_ab"]
        other_a, other_b = restore_rehearsal_ab_instances("odp-20260824-002")
        foreign_entries = [
            {"kind": "sql_instance", "name": "oday-prod-foundation-sql"},
            {"kind": "sql_database", "instance": "oday-prod-foundation-sql", "name": "oday"},
            {"kind": "sql_instance", "name": "oday"},
            {"kind": "sql_instance", "name": "oday-staging-pg"},
            {"kind": "sql_instance", "name": other_a},
            {"kind": "sql_instance", "name": other_b},
            {"kind": "sql_backup", "instance": self.target, "backup_id": "1"},
            {"kind": "sql_backup", "instance": "oday-prod-foundation-sql", "backup_id": "1"},
            {"kind": "sql_backup", "instance": self.source, "backup_id": "all"},
            {"kind": "sql_instance", "name": self.source, "project": "odayplus-prod-20260826"},
            # An instance without its creation identity, or with an empty one.
            {"kind": "sql_instance", "name": self.source},
            {"kind": "sql_instance", "name": self.target, "create_time": ""},
            "oday-staging-pg",
        ]
        for entry in foreign_entries:
            with self.subTest(entry=entry):
                proof = json.loads(json.dumps(passed))
                proof["cleanup"].append(entry)
                self.cloud.calls.clear()
                receipt = self.run_cleanup(self._verify_receipt(proof), dry_run=False)
                self.assertFalse(receipt.success)
                self.assertIn("outside the exact A/B allowlist refused", " ".join(receipt.errors))
                self.assertEqual(receipt.resources, [])
                self.assertFalse(self.cloud.calls)

    def test_cleanup_refuses_another_release_or_project_or_a_missing_plan(self) -> None:
        passed = self.run_drill()["restore_ab"]
        self.cloud.calls.clear()
        cases = [
            (self._verify_receipt(passed), "odp-20260824-002", "verify receipt"),
            ({**self._verify_receipt(passed), "action": "create"}, None, "verify receipt"),
            ({**self._verify_receipt(passed), "resources": []}, None, "no A/B restore cleanup plan"),
            (self._verify_receipt({**passed, "project_id": "odayplus-prod-20260826"}), None, "exact A/B allowlist"),
            (self._verify_receipt({**passed, "target_instance": "oday-staging-pg"}), None, "exact A/B allowlist"),
            (self._verify_receipt({**passed, "cleanup": []}), None, "plan is empty"),
        ]
        for receipt_input, release_id, message in cases:
            with self.subTest(message=message, release_id=release_id):
                receipt = self.run_cleanup(receipt_input, dry_run=False, release_id=release_id)
                self.assertFalse(receipt.success)
                self.assertIn(message, " ".join(receipt.errors))
                self.assertFalse(self.cloud.calls)

    def mutations_only(self) -> list[list[str]]:
        return [argv for argv in self.cloud.calls if argv[1:3] != ["instances", "describe"]]

    def test_stale_partial_receipt_never_deletes_a_same_name_recreation(self) -> None:
        # Run 1 fails before the backup; its partial receipt still lists A/B.
        self.cloud.operation_overrides["create_database"] = {"status": "RUNNING"}
        stale = self.assert_failed(self.run_drill(), "create_database")
        self.assertEqual(
            stale["cleanup"],
            [
                {"kind": "sql_instance", "name": self.source, "create_time": "2026-12-01T02:00:00.000Z"},
                {"kind": "sql_instance", "name": self.target, "create_time": "2026-12-01T02:00:00.000Z"},
            ],
        )
        # The owner retires them and recreates the same names for another run.
        for name in (self.source, self.target):
            self.cloud.instances[name]["createTime"] = "2026-12-01T05:30:00.000Z"
        self.cloud.calls.clear()
        receipt = self.run_cleanup(self._verify_receipt(stale), dry_run=False)
        self.assertFalse(receipt.success)
        self.assertIn("a same-name instance is not this run's", " ".join(receipt.errors))
        self.assertEqual(receipt.resources, [])
        self.assertFalse(self.mutations_only())
        self.assertEqual(set(self.cloud.instances), {self.source, self.target})

    def test_cleanup_deletes_nothing_when_one_instance_was_recreated_or_is_gone(self) -> None:
        passed = self.run_drill()["restore_ab"]
        for label, change in (
            ("recreated B", lambda: self.cloud.instances[self.target].update(createTime="2026-12-01T05:30:00.000Z")),
            ("missing B", lambda: self.cloud.instances.pop(self.target)),
            ("project", lambda: self.cloud.instances[self.target].update(project="odayplus-prod-20260826")),
        ):
            with self.subTest(case=label):
                self.cloud = _FakeRestoreCloudSql(self.project_id, self.source, self.target)
                change()
                receipt = self.run_cleanup(self._verify_receipt(passed), dry_run=False)
                self.assertFalse(receipt.success)
                self.assertIn(self.target, " ".join(receipt.errors))
                self.assertEqual(receipt.resources, [])
                # Not even A's backup or A itself is touched.
                self.assertFalse(self.mutations_only())

    def test_cleanup_refuses_retention_that_would_outlive_deletion(self) -> None:
        passed = self.run_drill()["restore_ab"]
        for setting, message in (
            ({"retainBackupsOnDelete": True}, "retainBackupsOnDelete"),
            ({"finalBackupConfig": {"enabled": True, "retentionDays": 30}}, "final backup"),
            ({"deletionProtectionEnabled": True}, "deletion protection"),
        ):
            with self.subTest(setting=setting):
                self.cloud = _FakeRestoreCloudSql(self.project_id, self.source, self.target)
                self.cloud.instances[self.source]["settings"].update(setting)
                receipt = self.run_cleanup(self._verify_receipt(passed), dry_run=False)
                self.assertFalse(receipt.success)
                self.assertIn(message, " ".join(receipt.errors))
                self.assertFalse(self.mutations_only())

    def test_backup_without_a_bound_source_identity_is_refused(self) -> None:
        from product_ops.deployment.staging_lifecycle import restore_ab_proof_errors

        passed = self.run_drill()["restore_ab"]
        proof = json.loads(json.dumps(passed))
        proof["cleanup"] = [entry for entry in proof["cleanup"] if entry.get("name") != self.source]
        self.cloud.calls.clear()
        receipt = self.run_cleanup(self._verify_receipt(proof), dry_run=False)
        self.assertFalse(receipt.success)
        self.assertIn("without A's creation identity", " ".join(receipt.errors))
        self.assertFalse(self.cloud.calls)
        self.assertIn(
            f"source instance {self.source} is not bound to its creation identity in the cleanup plan",
            restore_ab_proof_errors(
                proof, release_id=self.release_id, project_id=self.project_id, alembic_revision=self.revision
            ),
        )

    def test_raw_output_keeps_the_exact_object_bytes_for_hashing(self) -> None:
        import hashlib
        import subprocess
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import (
            _live_gcloud,
            _restore_ab_parse_readback,
        )

        original = b"odp_restore_ab,a1b2c3d4e5f6,64,64," + b"c" * 64 + b"\r\n"
        completed = subprocess.CompletedProcess(["gcloud"], 0, stdout=original, stderr=b"")
        with patch("product_ops.deployment.staging_lifecycle.subprocess.run", return_value=completed) as run:
            output = _live_gcloud(["storage", "cat", "gs://bucket/x.csv"], raw_output=True)
        self.assertFalse(run.call_args.kwargs["text"])
        self.assertEqual(hashlib.sha256(output.encode()).hexdigest(), hashlib.sha256(original).hexdigest())
        self.assertEqual(_restore_ab_parse_readback(output)["row_count"], 64)
        stripped = subprocess.CompletedProcess(["gcloud"], 0, stdout=original.decode(), stderr="")
        with patch("product_ops.deployment.staging_lifecycle.subprocess.run", return_value=stripped):
            self.assertEqual(
                _live_gcloud(["storage", "cat", "gs://bucket/x.csv"], capture_output=True), original.decode().strip()
            )

    def test_cleanup_stops_at_the_first_failed_deletion(self) -> None:
        from product_ops.deployment.staging_lifecycle import GcloudExitError

        proof = self.run_drill()["restore_ab"]
        self.cloud.calls.clear()
        original = self.cloud.__call__

        def failing(argv: Sequence[str], **kwargs: Any) -> str:
            if list(argv[:3]) == ["sql", "instances", "delete"]:
                self.cloud.calls.append(list(argv))
                raise GcloudExitError("gcloud sql instances delete failed with exit status 1", returncode=1)
            return original(argv, **kwargs)

        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import cleanup_restore_rehearsal_ab

        with patch("product_ops.deployment.staging_lifecycle._live_gcloud", side_effect=failing):
            receipt = cleanup_restore_rehearsal_ab(
                self._verify_receipt(proof), release_id=self.release_id, project_id=self.project_id, dry_run=False
            )
        self.assertFalse(receipt.success)
        self.assertEqual([item["kind"] for item in receipt.resources], ["sql_backup"])
        self.assertEqual(len([argv for argv in self.cloud.calls if argv[1:3] == ["instances", "delete"]]), 1)

    def test_cleanup_cli_validates_the_receipt_plan_in_dry_run(self) -> None:
        proof = self.run_drill()["restore_ab"]
        with tempfile.TemporaryDirectory() as tmp:
            receipt_path = Path(tmp) / "verify.json"
            out_path = Path(tmp) / "cleanup.json"
            receipt_path.write_text(json.dumps(self._verify_receipt(proof)), encoding="utf-8")
            code = main([
                "cleanup-restore-ab",
                "--release-id", self.release_id,
                "--project-id", self.project_id,
                "--verify-receipt", str(receipt_path),
                "--dry-run",
                "--receipt", str(out_path),
            ])
            written = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(code, 0)
        self.assertEqual(written["action"], "cleanup-restore-ab")
        self.assertEqual([item["status"] for item in written["resources"]], ["planned"] * 3)

    def test_verify_cli_passes_the_ab_revision_to_the_executor(self) -> None:
        from product_ops.deployment.staging_lifecycle import parse_args

        args = parse_args([
            "verify", "--release-id", self.release_id, "--candidate-sha", self.candidate_sha,
            "--manifest-digest", self.manifest_digest, "--project-id", self.project_id,
            "--release-profile", "core-ops", "--restore-ab-alembic-revision", self.revision,
        ])
        self.assertEqual(args.restore_ab_alembic_revision, self.revision)
        self.assertEqual(parse_args([
            "verify", "--release-id", self.release_id, "--candidate-sha", self.candidate_sha,
            "--manifest-digest", self.manifest_digest, "--project-id", self.project_id,
            "--release-profile", "core-ops",
        ]).restore_ab_alembic_revision, "")

    def test_create_resolves_restore_ab_service_accounts_only_when_revision_is_set(self) -> None:
        from unittest.mock import patch

        from product_ops.deployment.staging_lifecycle import (
            GcloudExitError,
            StagingConfig,
            generate_tfvars,
            resolve_restore_ab_service_accounts,
        )

        kms_key = f"projects/{self.project_id}/locations/asia-east1/keyRings/oday-staging-runtime/cryptoKeys/oday-staging-runtime"
        deployer_sa = f"github-deployer@{self.project_id}.iam.gserviceaccount.com"

        # Without the revision, tfvars omits the A/B service account variable.
        default_tfvars = generate_tfvars(
            StagingConfig(
                release_id=self.release_id,
                candidate_sha=self.candidate_sha,
                manifest_digest=self.manifest_digest,
                project_id=self.project_id,
                kms_key_id=kms_key,
                deployer_service_account_email=deployer_sa,
                owner_task_id="ODP-CORE-OPS-RECOVERY-WIRING-1783",
            )
        )
        self.assertNotIn("restore_rehearsal_ab_service_account_emails", default_tfvars)

        # Refuses when serviceAccountEmailAddress is missing from readback.
        with (
            patch("product_ops.deployment.staging_lifecycle._live_gcloud", side_effect=self.cloud),
            self.assertRaisesRegex(RuntimeError, "serviceAccountEmailAddress readback is empty"),
        ):
            resolve_restore_ab_service_accounts(
                self.release_id, project_id=self.project_id, region="asia-east1"
            )

        self.cloud.instances[self.source]["serviceAccountEmailAddress"] = f"{self.source}@gcp-sa-cloud-sql.iam.gserviceaccount.com"
        self.cloud.instances[self.target]["serviceAccountEmailAddress"] = f"{self.target}@gcp-sa-cloud-sql.iam.gserviceaccount.com"

        # With the revision, exactly restore_rehearsal_ab_instances(release_id) are read back.
        self.cloud.calls.clear()
        with patch("product_ops.deployment.staging_lifecycle._live_gcloud", side_effect=self.cloud):
            emails = resolve_restore_ab_service_accounts(
                self.release_id, project_id=self.project_id, region="asia-east1"
            )
        self.assertEqual(
            emails,
            (
                self.cloud.instances[self.source]["serviceAccountEmailAddress"],
                self.cloud.instances[self.target]["serviceAccountEmailAddress"],
            ),
        )
        self.assertEqual(
            [argv[:4] for argv in self.cloud.calls],
            [
                ["sql", "instances", "describe", self.source],
                ["sql", "instances", "describe", self.target],
            ],
        )

        with_ab_tfvars = generate_tfvars(
            StagingConfig(
                release_id=self.release_id,
                candidate_sha=self.candidate_sha,
                manifest_digest=self.manifest_digest,
                project_id=self.project_id,
                kms_key_id=kms_key,
                deployer_service_account_email=deployer_sa,
                owner_task_id="ODP-CORE-OPS-RECOVERY-WIRING-1783",
                restore_rehearsal_ab_service_account_emails=emails,
            )
        )
        self.assertEqual(with_ab_tfvars["restore_rehearsal_ab_service_account_emails"], list(emails))

        # Refuses when an instance fails restore_ab_instance_errors (e.g. REGIONAL HA).
        self.cloud.instances[self.target]["settings"]["availabilityType"] = "REGIONAL"
        with (
            patch("product_ops.deployment.staging_lifecycle._live_gcloud", side_effect=self.cloud),
            self.assertRaisesRegex(RuntimeError, "only ZONAL"),
        ):
            resolve_restore_ab_service_accounts(
                self.release_id, project_id=self.project_id, region="asia-east1"
            )
        self.cloud.instances[self.target]["settings"]["availabilityType"] = "ZONAL"

        # Refuses when either instance is missing/unreadable.
        def missing_target(argv: Sequence[str], **kwargs: Any) -> str:
            if list(argv[:4]) == ["sql", "instances", "describe", self.target]:
                raise GcloudExitError("not found", returncode=1)
            return self.cloud(argv, **kwargs)

        with (
            patch("product_ops.deployment.staging_lifecycle._live_gcloud", side_effect=missing_target),
            self.assertRaisesRegex(RuntimeError, "could not be read back"),
        ):
            resolve_restore_ab_service_accounts(
                self.release_id, project_id=self.project_id, region="asia-east1"
            )
