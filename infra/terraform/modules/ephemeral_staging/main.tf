# Ephemeral Staging Module
#
# Creates release-scoped isolation resources for a single ephemeral staging
# deployment. Long-lived infrastructure (Cloud SQL instance, VPC, KMS key,
# Artifact Registry) is referenced by input, not created here.
#
# Each release gets:
#   - Isolated database + user with per-release credentials
#   - Release-scoped GCS bucket prefix for snapshots/artifacts
#   - Dedicated service accounts with minimal IAM
#   - Release-scoped Pub/Sub messaging (jobs + DLQ) with CMEK encryption
#   - Release-scoped Cloud Run services (API + Web)
#   - A serverless NEG for the Web, attached to the persistent
#     console-staging load balancer by staging_lifecycle.py
#   - Release-owned local identity JWT signing key for human password login
#   - A release-scoped first administrator (bootstrap job + two generated
#     secrets) the live E2E gate signs in as through the password form
#   - Cloud Scheduler trigger starting paused
#   - Label-capable resources tagged with owner/created_at/expires_at labels;
#     unsupported child resources tracked by the release ownership manifest
#
# Cleanup relies on precise label matching, never broad wildcards.

terraform {
  required_version = ">= 1.6.0"

  # The workflow supplies a protected bucket and a release-scoped prefix at
  # init time. The backend is intentionally remote: local runner state may
  # contain generated database credentials and must not be the recovery or
  # cleanup authority after the runner exits.
  backend "gcs" {}

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 5.35"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  # Release ID normalized for naming and exact release_hash to guarantee uniqueness and prevent collision.
  # Lowercase before replacing punctuation so Terraform derives the same
  # canonical identity as staging_lifecycle.py.  Replacing uppercase bytes
  # first would make REL_1.0 become el-1-0 instead of rel-1-0 and leave the
  # release label/name cleanup paths unable to address the same resources.
  release_clean  = trim(replace(lower(var.release_id), "/[^a-z0-9-]/", "-"), "-")
  release_hash   = substr(sha256(var.release_id), 0, 8)
  release_prefix = length(local.release_clean) > 0 ? trim(substr(local.release_clean, 0, 54), "-") : "rel"
  release_label  = length(local.release_prefix) > 0 ? "${local.release_prefix}-${local.release_hash}" : "rel-${local.release_hash}"
  owner_clean    = trim(replace(lower(var.owner_task_id), "/[^a-z0-9_-]/", "-"), "-")
  owner_label    = length(local.owner_clean) <= 63 ? local.owner_clean : "${substr(local.owner_clean, 0, 54)}-${substr(sha256(var.owner_task_id), 0, 8)}"

  # Release-scoped tenant isolation.
  # The runtime stores tenant_id in PostgreSQL UUID columns, so the derived
  # tenant is the RFC 4122 UUIDv5 of "oday-plus:ephemeral-staging:tenant:" +
  # the raw release_id in the URL namespace (6ba7b811-9dad-11d1-80b4-00c04fd430c8).
  # staging_lifecycle.derive_release_tenant_id computes the identical value,
  # which is what the generated tfvars pass back in; a null or empty
  # var.tenant_id must resolve to the same tenant. An explicit tenant_id
  # (including the earlier "tenant-<slug>-<hash>" form recorded in existing
  # release tfvars) still wins, so cleanup and hold of those releases plan as before.
  tenant_derived = uuidv5("url", "oday-plus:ephemeral-staging:tenant:${var.release_id}")
  tenant_id      = try(length(var.tenant_id) > 0, false) ? var.tenant_id : local.tenant_derived
  tenant_clean   = trim(replace(lower(local.tenant_id), "/[^a-z0-9_-]/", "-"), "-")
  tenant_label   = length(local.tenant_clean) <= 63 ? local.tenant_clean : "${substr(local.tenant_clean, 0, 54)}-${substr(sha256(local.tenant_id), 0, 8)}"

  # Service Account ID max 30 chars: "stg-" (4) + slug (13) + "-" (1) + hash (8) + suffix (3-4) = 29-30 chars.
  sa_slug       = trim(substr(local.release_clean, 0, 13), "-")
  sa_prefix     = "stg-${local.sa_slug}-${local.release_hash}"
  sa_runtime_id = "${local.sa_prefix}-rt"
  sa_web_id     = "${local.sa_prefix}-web"
  sa_worker_id  = "${local.sa_prefix}-wkr"

  audit_bucket = "oday-staging-audit-worm-${var.project_id}"
  audit_prefix = "audit-evidence/releases/${var.release_id}"
  audit_roles = var.audit_worm == null ? {} : {
    aw = "roles/storage.objectCreator"
    ar = var.audit_worm.recovery_get_role
  }
  audit_runtime_env = var.audit_worm == null ? {} : {
    ODP_AUDIT_WORM_SINK_URI                 = "gs://${local.audit_bucket}/${local.audit_prefix}"
    ODP_AUDIT_WORM_WRITER_SERVICE_ACCOUNT   = google_service_account.staging_audit["aw"].email
    ODP_AUDIT_WORM_RECOVERY_SERVICE_ACCOUNT = google_service_account.staging_audit["ar"].email
  }

  # Cloud SQL database name max 63 chars: "stg_" (4) + slug (40) + "_" (1) + hash (8) = 53 chars.
  db_slug_clean = replace(local.release_clean, "-", "_")
  db_slug       = substr(local.db_slug_clean, 0, 40)
  database_name = "stg_${local.db_slug}_${local.release_hash}"

  # Cloud SQL user name max 63 chars: "stg_" (4) + slug (36) + "_" (1) + hash (8) + "_app" (4) = 53 chars.
  db_user_slug  = substr(local.db_slug_clean, 0, 36)
  database_user = "stg_${local.db_user_slug}_${local.release_hash}_app"

  # Bucket name max 63 chars: "stg-" (4) + slug (12) + "-" (1) + hash (8) + "-data-" (6) + project_id (<= 30) = <= 61 chars.
  bucket_slug = substr(local.release_clean, 0, 12)
  bucket_name = "stg-${local.bucket_slug}-${local.release_hash}-data-${var.project_id}"

  # Cloud Run & Secret Manager & Pub/Sub prefix: "stg-" (4) + slug (24) + "-" (1) + hash (8) = 37 chars.
  res_slug           = substr(local.release_clean, 0, 24)
  name_prefix        = "stg-${local.res_slug}-${local.release_hash}"
  migration_job_name = "${local.name_prefix}-migration"
  worker_job_name    = "${local.name_prefix}-worker"
  scheduler_job_name = "${local.name_prefix}-scheduler"
  # Max 37 + 16 = 53 chars (Cloud Run job names stop at 63).
  admin_bootstrap_job_name = "${local.name_prefix}-admin-bootstrap"

  # ODP-CORE-OPS-STAGING-LIVE-GATE-001: the staging smoke principal for the
  # live E2E gate is this release's own runtime service account. The API
  # trusts it only through the principal map below (keyed by the account's
  # numeric id, created and destroyed with this release) for this
  # release-bound audience. No password, secret or IAM binding is added, and
  # no dev smoke/dev-admin input is read. Pinned in staging_lifecycle.py
  # (STAGING_SMOKE_TOKEN_AUDIENCE_PREFIX, STAGING_SMOKE_ROLES).
  smoke_token_audience = "urn:odp:staging-smoke:${local.release_label}"
  smoke_roles          = ["operations_manager", "model_owner", "data_owner"]

  # ODP-STAGING-PASSWORD-RUNTIME-WIRING-261114: human password login uses the
  # existing Web password -> durable identity/session/throttle -> local JWT ->
  # API AuthenticationBoundary chain, with the same local issuer the root stack
  # uses. The audience is bound to this release and is distinct from the smoke
  # audience, so a local user token is never a service token and vice versa.
  # The HMAC key is a release-owned secret (staging_identity_token_signing_key)
  # created and destroyed with this release; no dev/prod key cohort is read.
  local_identity_issuer   = "urn:odp:identity:local"
  local_identity_audience = "urn:odp:staging-identity:${local.release_label}"

  # ODP-EPHEMERAL-STAGING-ROLLOUT-001: the release-scoped password sign-in
  # account the live E2E gate signs in as (staging_lifecycle.py reads the
  # username from the staging_admin_account output). It exists only in this
  # release's database. No mail is ever sent to the address. The bootstrap
  # secret may live at most 72 hours (shared.identity.bootstrap) and never
  # outlives the release.
  admin_username             = "staging-admin"
  admin_email                = "staging-admin@console-staging.oday-plus.com.tw"
  admin_bootstrap_expires_at = timeadd(local.created_at, "${min(var.ttl_hours, 72)}h")

  # Immutable creation and expiration timestamps (ensures applies do not refresh TTL).
  # created_at is deliberately a required input. Terraform cannot safely invent
  # a creation time here: doing so would make a later, otherwise idempotent
  # apply move the cleanup deadline.
  created_at = var.created_at
  expires_at = timeadd(local.created_at, "${var.ttl_hours}h")

  # Caller-supplied labels are only additive. The lifecycle labels below are
  # authoritative and must win over an attempted override.
  resource_labels = merge(
    var.additional_labels,
    {
      app                    = "oday-plus"
      environment            = "staging"
      managed_by             = "terraform"
      ephemeral              = "true"
      release_id             = local.release_label
      tenant                 = local.tenant_label
      owner_task             = local.owner_label
      candidate_sha          = substr(var.candidate_sha, 0, 40)
      manifest_digest_prefix = substr(replace(var.manifest_digest, "sha256:", ""), 0, 16)
      created_at             = formatdate("YYYY-MM-DD-hh-mm-ss", local.created_at)
      expires_at             = formatdate("YYYY-MM-DD-hh-mm-ss", local.expires_at)
    },
  )

  ownership_description = join("; ", [
    "release=${local.release_label}",
    "tenant=${local.tenant_label}",
    "owner=${local.owner_label}",
    "expires=${local.expires_at}",
  ])
}

# Some GCP child resources (Cloud SQL databases/users, Secret Manager
# versions, service accounts, Scheduler jobs and IAM bindings) do not expose
# a labels field in the provider API. Keep their ownership metadata in the
# Terraform state as one release-scoped manifest, while label-capable parent
# resources carry the same labels in GCP. Cleanup must first match a
# label-capable parent and then destroy this exact release state; it must never
# infer ownership from a project-wide wildcard.
resource "terraform_data" "staging_ownership" {
  input = {
    labels = local.resource_labels
    resources = {
      tenant_id            = local.tenant_id
      database             = local.database_name
      database_user        = local.database_user
      bucket               = local.bucket_name
      runtime_service_acct = local.sa_runtime_id
      web_service_acct     = local.sa_web_id
      worker_service_acct  = local.sa_worker_id
      audit_writer_acct    = var.audit_worm == null ? "" : "${local.sa_prefix}-aw"
      audit_reader_acct    = var.audit_worm == null ? "" : "${local.sa_prefix}-ar"
      name_prefix          = local.name_prefix
      api_service          = "${local.name_prefix}-api"
      web_service          = "${local.name_prefix}-web"
      web_neg              = "${local.name_prefix}-web-neg"
      migration_job        = local.migration_job_name
      worker_job           = local.worker_job_name
      scheduler_job        = local.scheduler_job_name
      admin_bootstrap      = local.admin_bootstrap_job_name
      api_image            = var.api_image
      web_image            = var.web_image
      worker_image         = var.worker_image
      scheduler_image      = var.scheduler_image
    }
  }

  lifecycle {
    precondition {
      condition     = timecmp(var.created_at, timeadd(plantimestamp(), "5m")) <= 0
      error_message = "created_at cannot be in the future (exceeds current plan timestamp + 5 minutes)."
    }
    precondition {
      condition     = timecmp(local.expires_at, timeadd(plantimestamp(), "${var.ttl_hours + 1}h")) <= 0
      error_message = "expires_at exceeds maximum allowed TTL window from the current plan timestamp."
    }
    precondition {
      condition = var.audit_worm == null ? true : (
        var.release_profile == "full" &&
        var.audit_worm.foundation_sink_uri == "gs://${local.audit_bucket}/audit-evidence" &&
        var.audit_worm.recovery_get_role == "projects/${var.project_id}/roles/oday_staging_audit_evidence_get"
      )
      error_message = "Audit access requires the Full profile and this project's Staging Foundation audit outputs."
    }
  }

  triggers_replace = [
    var.release_id,
    local.tenant_id,
    var.candidate_sha,
    var.manifest_digest,
    var.api_image,
    var.web_image,
    var.worker_image,
    var.scheduler_image,
    var.created_at,
    local.expires_at,
  ]
}

# --- Isolated Database ---

resource "random_password" "staging_db" {
  length  = 48
  special = false

  keepers = {
    release_id = var.release_id
  }
}

resource "google_sql_database" "staging" {
  project  = var.project_id
  name     = local.database_name
  instance = var.cloud_sql_instance_name

  # The release user owns the migrated objects, so destroy must drop the
  # database before the user; Cloud SQL refuses to drop a role that owns objects.
  depends_on = [terraform_data.staging_ownership, google_sql_user.staging]
}

resource "google_sql_user" "staging" {
  project  = var.project_id
  name     = local.database_user
  instance = var.cloud_sql_instance_name
  password = random_password.staging_db.result

  depends_on = [terraform_data.staging_ownership]
}

# Staging database URL secret.
resource "google_secret_manager_secret" "staging_database_url" {
  project   = var.project_id
  secret_id = "${local.name_prefix}-database-url"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  labels = local.resource_labels
}

resource "google_secret_manager_secret_version" "staging_database_url" {
  secret = google_secret_manager_secret.staging_database_url.id
  secret_data = join("", [
    "postgresql://",
    local.database_user,
    ":",
    random_password.staging_db.result,
    "@/",
    local.database_name,
    "?host=/cloudsql/",
    var.cloud_sql_connection_name,
  ])

  depends_on = [
    terraform_data.staging_ownership,
    google_sql_database.staging,
    google_sql_user.staging,
  ]
}

# --- Isolated Bucket Prefix ---
# Use a dedicated bucket per release to guarantee label-precise cleanup.

resource "google_storage_bucket" "staging_data" {
  project                     = var.project_id
  name                        = local.bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = true
  labels                      = local.resource_labels

  versioning {
    enabled = true
  }

  encryption {
    default_kms_key_name = var.kms_key_id
  }

  # Auto-cleanup: objects older than TTL are deleted.
  lifecycle_rule {
    condition {
      age = var.ttl_hours < 24 ? 1 : ceil(var.ttl_hours / 24)
    }
    action {
      type = "Delete"
    }
  }
}

# --- Isolated Service Accounts ---

resource "google_service_account" "staging_runtime" {
  project      = var.project_id
  account_id   = local.sa_runtime_id
  display_name = "Staging ${var.release_id} runtime"
  description  = substr("Ephemeral staging runtime identity, TTL ${var.ttl_hours}h. ${local.ownership_description}", 0, 256)

  depends_on = [terraform_data.staging_ownership]
}

resource "google_service_account" "staging_web" {
  project      = var.project_id
  account_id   = local.sa_web_id
  display_name = "Staging ${var.release_id} web BFF"
  description  = substr("Ephemeral staging web identity, TTL ${var.ttl_hours}h. ${local.ownership_description}", 0, 256)

  depends_on = [terraform_data.staging_ownership]
}

resource "google_service_account" "staging_worker" {
  project      = var.project_id
  account_id   = local.sa_worker_id
  display_name = "Staging ${var.release_id} worker"
  description  = substr("Ephemeral staging worker identity, TTL ${var.ttl_hours}h. ${local.ownership_description}", 0, 256)

  depends_on = [terraform_data.staging_ownership]
}

resource "google_service_account" "staging_audit" {
  for_each     = local.audit_roles
  project      = var.project_id
  account_id   = "${local.sa_prefix}-${each.key}"
  display_name = "ODay Plus Staging audit ${each.key} ${local.release_hash}"

  depends_on = [terraform_data.staging_ownership]
}

# The Foundation owns the retained bucket and get-only role. This release
# owns only its two principals and prefix-bound access.
resource "google_storage_bucket_iam_member" "staging_audit_access" {
  for_each = local.audit_roles
  bucket   = local.audit_bucket
  role     = each.value
  member   = "serviceAccount:${google_service_account.staging_audit[each.key].email}"

  condition {
    title      = "${local.sa_prefix}-${each.key}"
    expression = "resource.name.startsWith(${jsonencode("projects/_/buckets/${local.audit_bucket}/objects/${local.audit_prefix}/")})"
  }
}

resource "google_service_account_iam_member" "staging_audit_token" {
  for_each           = local.audit_roles
  service_account_id = google_service_account.staging_audit[each.key].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.staging_runtime.email}"
}

# --- IAM: Runtime -> DB, Secrets, Bucket ---

resource "google_project_iam_member" "staging_runtime_cloudsql" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.staging_runtime.email}"
}

resource "google_secret_manager_secret_iam_member" "staging_runtime_db_url" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.staging_database_url.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.staging_runtime.email}"
}

resource "google_storage_bucket_iam_member" "staging_runtime_data" {
  bucket = google_storage_bucket.staging_data.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.staging_runtime.email}"
}

# The verify backup/restore drill exports the release database into this bucket
# and imports it back; Cloud SQL reads and writes the dump as the instance's own
# service account.
resource "google_storage_bucket_iam_member" "staging_sql_backup_drill" {
  count  = var.cloud_sql_service_account_email == null ? 0 : 1
  bucket = google_storage_bucket.staging_data.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${var.cloud_sql_service_account_email}"
}

# Optional #1783 W3 isolated A->B restore rehearsal: the two operator-created
# ZONAL instances import/export synthetic fixture rows via the release bucket.
# Unset by default so ordinary staging plans are unchanged; GCS's own service
# agent performs CMEK encryption, so no KMS grant is added here.
resource "google_storage_bucket_iam_member" "staging_sql_restore_rehearsal_ab" {
  for_each = toset(var.restore_rehearsal_ab_service_account_emails)
  bucket   = google_storage_bucket.staging_data.name
  role     = "roles/storage.objectAdmin"
  member   = "serviceAccount:${each.value}"
}

# Deployer can act as the staging service accounts.
resource "google_service_account_iam_member" "deployer_sa_user_runtime" {
  service_account_id = google_service_account.staging_runtime.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${var.deployer_service_account_email}"
}

resource "google_service_account_iam_member" "deployer_sa_user_web" {
  service_account_id = google_service_account.staging_web.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${var.deployer_service_account_email}"
}

resource "google_service_account_iam_member" "deployer_sa_user_worker" {
  service_account_id = google_service_account.staging_worker.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${var.deployer_service_account_email}"
}

# verify mints the smoke and transport ID tokens by impersonating this release's
# runtime SA; serviceAccountUser (actAs) does not include getOpenIdToken.
resource "google_service_account_iam_member" "deployer_id_token_runtime" {
  service_account_id = google_service_account.staging_runtime.name
  role               = "roles/iam.serviceAccountOpenIdTokenCreator"
  member             = "serviceAccount:${var.deployer_service_account_email}"
}

# Web -> API invoker.
resource "google_cloud_run_v2_service_iam_member" "staging_web_invokes_api" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.staging_api.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.staging_web.email}"
}

# Worker / Cloud Scheduler -> API invoker.
resource "google_cloud_run_v2_service_iam_member" "staging_worker_invokes_api" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.staging_api.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.staging_worker.email}"
}

# verify operator (the release runtime SA) -> API and Web invoker, service-scoped.
resource "google_cloud_run_v2_service_iam_member" "staging_runtime_invokes_api" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.staging_api.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.staging_runtime.email}"
}

resource "google_cloud_run_v2_service_iam_member" "staging_runtime_invokes_web" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.staging_web.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.staging_runtime.email}"
}

# --- Custom domain (console-staging.oday-plus.com.tw) ---
#
# The staging foundation owns the persistent global external HTTPS load
# balancer, static IP and managed certificate (infra/terraform/load_balancer.tf).
# A load balancer forwards browser requests without a Cloud Run identity
# token, so the Web -- and only the Web -- is publicly invocable, as the
# production Web is (its web_invoker_members is public). Its application
# routes stay behind the password sign-in session; the API stays IAM-only.
resource "google_cloud_run_v2_service_iam_member" "staging_web_public" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.staging_web.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# The release owns only its serverless NEG. staging_lifecycle.py attaches it to
# the foundation backend service in the web_custom_domain verify stage and
# detaches it before this state is destroyed (a NEG still in use cannot be
# deleted). NEGs carry no labels; the ownership manifest records it.
resource "google_compute_region_network_endpoint_group" "staging_web" {
  project               = var.project_id
  name                  = "${local.name_prefix}-web-neg"
  region                = var.region
  network_endpoint_type = "SERVERLESS"

  cloud_run {
    service = google_cloud_run_v2_service.staging_web.name
  }
}

# --- Pub/Sub Messaging ---

resource "google_pubsub_topic" "staging_jobs" {
  project      = var.project_id
  name         = "${local.name_prefix}-jobs"
  kms_key_name = var.kms_key_id
  labels       = local.resource_labels

  message_storage_policy {
    allowed_persistence_regions = [var.region]
  }
}

resource "google_pubsub_topic" "staging_jobs_dlq" {
  project      = var.project_id
  name         = "${local.name_prefix}-jobs-dlq"
  kms_key_name = var.kms_key_id
  labels       = local.resource_labels

  message_storage_policy {
    allowed_persistence_regions = [var.region]
  }
}

resource "google_pubsub_subscription" "staging_jobs" {
  project = var.project_id
  name    = "${local.name_prefix}-jobs"
  topic   = google_pubsub_topic.staging_jobs.id

  ack_deadline_seconds       = 60
  retain_acked_messages      = false
  message_retention_duration = "${var.ttl_hours * 3600}s"

  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.staging_jobs_dlq.id
    max_delivery_attempts = 5
  }

  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "300s"
  }

  labels = local.resource_labels
}

resource "google_pubsub_subscription" "staging_jobs_dlq" {
  project = var.project_id
  name    = "${local.name_prefix}-jobs-dlq"
  topic   = google_pubsub_topic.staging_jobs_dlq.id

  ack_deadline_seconds       = 60
  retain_acked_messages      = false
  message_retention_duration = "${var.ttl_hours * 3600}s"

  labels = local.resource_labels
}

resource "google_pubsub_topic_iam_member" "staging_runtime_publisher" {
  project = var.project_id
  topic   = google_pubsub_topic.staging_jobs.name
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:${google_service_account.staging_runtime.email}"
}

resource "google_pubsub_subscription_iam_member" "staging_worker_subscriber" {
  project      = var.project_id
  subscription = google_pubsub_subscription.staging_jobs.name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${google_service_account.staging_worker.email}"
}

# --- Cloud Run Staging Services ---

resource "random_password" "staging_cursor_signing_key" {
  length  = 64
  special = false
}

resource "google_secret_manager_secret" "staging_cursor_signing_key" {
  project   = var.project_id
  secret_id = "${local.name_prefix}-cursor-signing-key"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  labels = local.resource_labels
}

resource "google_secret_manager_secret_version" "staging_cursor_signing_key" {
  secret      = google_secret_manager_secret.staging_cursor_signing_key.id
  secret_data = random_password.staging_cursor_signing_key.result

  depends_on = [terraform_data.staging_ownership]
}

resource "google_secret_manager_secret_iam_member" "staging_runtime_cursor_key" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.staging_cursor_signing_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.staging_runtime.email}"
}

resource "random_password" "staging_web_session" {
  length  = 64
  special = false
}

resource "google_secret_manager_secret" "staging_web_session" {
  project   = var.project_id
  secret_id = "${local.name_prefix}-web-session"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  labels = local.resource_labels
}

resource "google_secret_manager_secret_version" "staging_web_session" {
  secret      = google_secret_manager_secret.staging_web_session.id
  secret_data = random_password.staging_web_session.result

  depends_on = [terraform_data.staging_ownership]
}

resource "google_secret_manager_secret_iam_member" "staging_web_session" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.staging_web_session.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.staging_web.email}"
}

# Release-owned local identity JWT signing key (ODP_IDENTITY_TOKEN_SIGNING_KEY).
# The Web signs the application JWT with it after a durable password session
# is created and the API verifies it; nothing else mounts it. It is separate
# from the Web session seal and from the intake cursor key.
resource "random_password" "staging_identity_token_signing_key" {
  length  = 64
  special = false
}

resource "google_secret_manager_secret" "staging_identity_token_signing_key" {
  project   = var.project_id
  secret_id = "${local.name_prefix}-identity-signing-key"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  labels = local.resource_labels
}

resource "google_secret_manager_secret_version" "staging_identity_token_signing_key" {
  secret      = google_secret_manager_secret.staging_identity_token_signing_key.id
  secret_data = random_password.staging_identity_token_signing_key.result

  depends_on = [terraform_data.staging_ownership]
}

# Verifier side: the API runs as the release runtime account.
resource "google_secret_manager_secret_iam_member" "staging_runtime_identity_signing_key" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.staging_identity_token_signing_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.staging_runtime.email}"
}

# Signer side: the Web BFF mints the local JWT after password login.
resource "google_secret_manager_secret_iam_member" "staging_web_identity_signing_key" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.staging_identity_token_signing_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.staging_web.email}"
}

# --- Release-scoped password sign-in account (live E2E gate) ---
#
# ODP-EPHEMERAL-STAGING-ROLLOUT-001: password sign-in is the only human sign-in
# on staging (Google user OAuth is off, D15), so every release proves it with
# an account that exists only in this release's database. The account is the
# first platform_admin, created by the product's own deployment bootstrap
# (python -m shared.identity.bootstrap) from a release-generated one-time
# secret; the live gate then rotates it to the release-generated sign-in
# password through the Web first-login flow. Both values are random per
# release, live only in this state and these two release-owned secrets, and
# are destroyed with the release (and with its database). Nothing comes from
# a dev credential or from a caller variable.
resource "random_password" "staging_admin_initial" {
  length  = 40
  special = false
}

resource "google_secret_manager_secret" "staging_admin_initial" {
  project   = var.project_id
  secret_id = "${local.name_prefix}-admin-initial"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  labels = local.resource_labels
}

resource "google_secret_manager_secret_version" "staging_admin_initial" {
  secret      = google_secret_manager_secret.staging_admin_initial.id
  secret_data = random_password.staging_admin_initial.result

  depends_on = [terraform_data.staging_ownership]
}

# The bootstrap job (release runtime account) is the only workload that reads
# the one-time secret; the verify deployer also reads it, with its existing
# project-level Secret Manager role, to drive the first-login rotation.
resource "google_secret_manager_secret_iam_member" "staging_runtime_admin_initial" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.staging_admin_initial.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.staging_runtime.email}"
}

# The operational sign-in password. No workload mounts it: only the verify
# deployer reads it, in memory, to sign in through the Web.
resource "random_password" "staging_admin_sign_in" {
  length  = 40
  special = false
}

resource "google_secret_manager_secret" "staging_admin_sign_in" {
  project   = var.project_id
  secret_id = "${local.name_prefix}-admin-sign-in"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  labels = local.resource_labels
}

resource "google_secret_manager_secret_version" "staging_admin_sign_in" {
  secret      = google_secret_manager_secret.staging_admin_sign_in.id
  secret_data = random_password.staging_admin_sign_in.result

  depends_on = [terraform_data.staging_ownership]
}

# The Web identity, session and login-throttle stores are the existing durable
# Postgres stores; they read this release's database URL (same database as the
# API, as in the root stack) through the Cloud SQL connector.
resource "google_project_iam_member" "staging_web_cloudsql" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.staging_web.email}"
}

resource "google_secret_manager_secret_iam_member" "staging_web_db_url" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.staging_database_url.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.staging_web.email}"
}

resource "google_cloud_run_v2_service" "staging_api" {
  project  = var.project_id
  name     = "${local.name_prefix}-api"
  location = var.region
  # verify runs on a GitHub-hosted runner and reads this API directly, so an
  # internal-LB-only ingress is unreachable. Access stays IAM-only (no public
  # invoker), matching the production API that deploy_cloud_run_waji.sh creates.
  # Owner decision 2026-10-29 (蔡尚志), design §12.5.1 item 3.
  ingress = "INGRESS_TRAFFIC_ALL"

  template {
    service_account       = google_service_account.staging_runtime.email
    execution_environment = "EXECUTION_ENVIRONMENT_GEN2"
    timeout               = "300s"

    scaling {
      # Keep 1 warm instance while the TTL-bounded ephemeral staging release
      # exists: cold API boot (~27s) exceeds the Web BFF 10s upstream timeout
      # (WEB_API_UPSTREAM_TIMEOUT 504).
      min_instance_count = 1
      max_instance_count = 2
    }

    vpc_access {
      network_interfaces {
        network    = var.network_name
        subnetwork = var.subnetwork_name
      }
      # Every packet follows the controlled VPC path. The foundation does not
      # provide Cloud NAT and its default-deny firewall blocks public targets;
      # the live rehearsal proves that deny boundary.
      egress = "ALL_TRAFFIC"
    }

    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = [var.cloud_sql_connection_name]
      }
    }

    containers {
      image = var.api_image

      ports {
        name           = "http1"
        container_port = 8000
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }

      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }

      env {
        name  = "APP_ENV"
        value = "staging"
      }
      env {
        name  = "ODAY_ENV"
        value = "staging"
      }
      env {
        name  = "ODAY_LOG_FORMAT"
        value = "json"
      }
      env {
        name  = "ODAY_RELEASE_SHA"
        value = var.candidate_sha
      }
      env {
        name  = "ODP_RELEASE_MANIFEST_DIGEST"
        value = var.manifest_digest
      }
      env {
        name  = "ODP_DEPLOY_ENV"
        value = "staging"
      }
      dynamic "env" {
        for_each = local.audit_runtime_env
        content {
          name  = env.key
          value = env.value
        }
      }
      env {
        name  = "ODP_RELEASE_PROFILE"
        value = var.release_profile
      }
      env {
        name  = "ODP_TENANT_ID"
        value = local.tenant_id
      }
      env {
        name  = "ODP_SCHEDULED_INGESTION_TENANT_ID"
        value = local.tenant_id
      }
      env {
        name  = "ODP_EXTERNAL_PROVIDER_MODE"
        value = "disabled"
      }
      env {
        name  = "ODP_OBJECT_STORE"
        value = "gcs"
      }
      env {
        name  = "ODP_PERSISTENCE"
        value = "postgresql"
      }
      env {
        name  = "ODP_PRODUCT_MODE"
        value = "production"
      }
      env {
        name  = "ODP_REQUIRE_LIVE_DATA"
        value = "true"
      }
      env {
        name  = "ODP_SOURCE_SNAPSHOT_BUCKET"
        value = google_storage_bucket.staging_data.name
      }
      env {
        name  = "ODP_MODEL_ARTIFACT_BUCKET"
        value = google_storage_bucket.staging_data.name
      }
      env {
        name  = "ODP_STAGING_RELEASE_ID"
        value = var.release_id
      }
      env {
        name  = "ODP_JOBS_TOPIC"
        value = google_pubsub_topic.staging_jobs.id
      }
      env {
        name  = "ODP_JOBS_SUBSCRIPTION"
        value = google_pubsub_subscription.staging_jobs.name
      }
      env {
        name  = "ODP_JOBS_DLQ_TOPIC"
        value = google_pubsub_topic.staging_jobs_dlq.id
      }
      # Service-identity auth for the release-scoped smoke principal only
      # (same issuer/JWKS defaults as the root stack's service_auth_*).
      env {
        name  = "ODP_AUTH_SERVICE_ISSUER"
        value = "https://accounts.google.com"
      }
      env {
        name  = "ODP_AUTH_SERVICE_JWKS_URI"
        value = "https://www.googleapis.com/oauth2/v3/certs"
      }
      env {
        name  = "ODP_AUTH_SERVICE_AUDIENCES"
        value = local.smoke_token_audience
      }
      env {
        name = "ODP_AUTH_PRINCIPAL_MAP"
        value = jsonencode({
          (google_service_account.staging_runtime.unique_id) = {
            roles     = local.smoke_roles
            tenant_id = local.tenant_id
          }
        })
      }
      env {
        name = "ODAY_DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.staging_database_url.secret_id
            version = google_secret_manager_secret_version.staging_database_url.version
          }
        }
      }
      env {
        name = "ODP_INTAKE_CURSOR_SIGNING_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.staging_cursor_signing_key.secret_id
            version = google_secret_manager_secret_version.staging_cursor_signing_key.version
          }
        }
      }
      # Human password login (local JWT) verifier inputs; password-first mode,
      # Google user OAuth stays off (D15).
      env {
        name  = "ODP_AUTH_MODE"
        value = "local"
      }
      env {
        name  = "ODP_AUTH_LOCAL_ISSUER"
        value = local.local_identity_issuer
      }
      env {
        name  = "ODP_AUTH_LOCAL_AUDIENCES"
        value = local.local_identity_audience
      }
      env {
        name = "ODP_IDENTITY_TOKEN_SIGNING_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.staging_identity_token_signing_key.secret_id
            version = google_secret_manager_secret_version.staging_identity_token_signing_key.version
          }
        }
      }

      startup_probe {
        initial_delay_seconds = 5
        timeout_seconds       = 5
        period_seconds        = 10
        failure_threshold     = 30

        http_get {
          path = "/readiness"
          port = 8000
        }
      }

      liveness_probe {
        initial_delay_seconds = 30
        timeout_seconds       = 5
        period_seconds        = 30
        failure_threshold     = 3

        http_get {
          path = "/liveness"
          port = 8000
        }
      }
    }
  }

  labels = local.resource_labels

  depends_on = [
    google_storage_bucket_iam_member.staging_audit_access,
    google_service_account_iam_member.staging_audit_token,
    google_project_iam_member.staging_runtime_cloudsql,
    google_secret_manager_secret_iam_member.staging_runtime_db_url,
    google_secret_manager_secret_iam_member.staging_runtime_cursor_key,
    google_secret_manager_secret_iam_member.staging_runtime_identity_signing_key,
    google_secret_manager_secret_version.staging_database_url,
    google_secret_manager_secret_version.staging_cursor_signing_key,
    google_secret_manager_secret_version.staging_identity_token_signing_key,
    google_storage_bucket_iam_member.staging_runtime_data,
  ]
}

resource "google_cloud_run_v2_service" "staging_web" {
  project  = var.project_id
  name     = "${local.name_prefix}-web"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    service_account       = google_service_account.staging_web.email
    execution_environment = "EXECUTION_ENVIRONMENT_GEN2"
    timeout               = "300s"

    scaling {
      # Keep 1 warm Web instance behind oday-staging-web-lb to avoid
      # scale-to-zero cold-start / Serverless NEG handoff 502s between
      # web_custom_domain and live_e2e_gate within the release TTL.
      min_instance_count = 1
      max_instance_count = 2
    }

    vpc_access {
      network_interfaces {
        network    = var.network_name
        subnetwork = var.subnetwork_name
      }
      # Every packet follows the controlled VPC path. The foundation does not
      # provide Cloud NAT and its default-deny firewall blocks public targets;
      # the live rehearsal proves that deny boundary.
      egress = "ALL_TRAFFIC"
    }

    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = [var.cloud_sql_connection_name]
      }
    }

    containers {
      image = var.web_image

      ports {
        name           = "http1"
        container_port = 3000
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
        cpu_idle          = true
        startup_cpu_boost = true
      }

      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }

      env {
        name  = "ODAY_RELEASE_SHA"
        value = var.candidate_sha
      }
      env {
        name  = "ODP_RELEASE_MANIFEST_DIGEST"
        value = var.manifest_digest
      }
      env {
        name  = "ODP_API_BASE_URL"
        value = google_cloud_run_v2_service.staging_api.uri
      }
      env {
        name  = "ODP_API_SERVICE_AUDIENCE"
        value = google_cloud_run_v2_service.staging_api.uri
      }
      env {
        name  = "ODP_DEPLOY_ENV"
        value = "staging"
      }
      env {
        name  = "ODP_RELEASE_PROFILE"
        value = var.release_profile
      }
      env {
        name  = "ODP_TENANT_ID"
        value = local.tenant_id
      }
      env {
        name  = "ODP_PRODUCT_MODE"
        value = "production"
      }
      env {
        name  = "ODP_REQUIRE_LIVE_DATA"
        value = "true"
      }
      env {
        name  = "ODP_STAGING_RELEASE_ID"
        value = var.release_id
      }
      env {
        name = "ODP_WEB_SESSION_SECRET"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.staging_web_session.secret_id
            version = google_secret_manager_secret_version.staging_web_session.version
          }
        }
      }
      # Human password login: the existing durable identity/session/throttle
      # stores (database URL) and the local JWT signer (issuer, audience, key)
      # that the API above verifies. Password-first; Google user OAuth is off
      # (D15) and production mode never trusts legacy identity headers.
      env {
        name  = "ODP_AUTH_MODE"
        value = "local"
      }
      env {
        name  = "ODP_AUTH_LOCAL_ISSUER"
        value = local.local_identity_issuer
      }
      env {
        name  = "ODP_AUTH_LOCAL_AUDIENCES"
        value = local.local_identity_audience
      }
      # The governed public origin users sign in at (var.web_base_url, written
      # by staging_lifecycle.py). The login redirect and the host-only session
      # cookie stay on that host; the app's own Host/CSRF/cookie rules are
      # unchanged and trust no forwarded host.
      env {
        name  = "ODP_WEB_BASE_URL"
        value = var.web_base_url
      }
      env {
        name  = "ODP_WEB_ALLOW_LEGACY_TRUSTED_HEADERS"
        value = "false"
      }
      env {
        name = "ODAY_DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.staging_database_url.secret_id
            version = google_secret_manager_secret_version.staging_database_url.version
          }
        }
      }
      env {
        name = "ODP_IDENTITY_TOKEN_SIGNING_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.staging_identity_token_signing_key.secret_id
            version = google_secret_manager_secret_version.staging_identity_token_signing_key.version
          }
        }
      }

      startup_probe {
        initial_delay_seconds = 2
        timeout_seconds       = 3
        period_seconds        = 5
        failure_threshold     = 30

        tcp_socket {
          port = 3000
        }
      }

      # No liveness probe: Cloud Run rejects a TCP socket liveness probe
      # (CreateService INVALID_ARGUMENT, staging deploy 43566488597) and the
      # Web serves no health path for an HTTP one. This matches the live dev
      # oday-web service, which runs with the TCP startup probe only.
    }
  }

  labels = local.resource_labels

  depends_on = [
    google_cloud_run_v2_service_iam_member.staging_web_invokes_api,
    google_project_iam_member.staging_web_cloudsql,
    google_secret_manager_secret_iam_member.staging_web_session,
    google_secret_manager_secret_iam_member.staging_web_db_url,
    google_secret_manager_secret_iam_member.staging_web_identity_signing_key,
    google_secret_manager_secret_version.staging_web_session,
    google_secret_manager_secret_version.staging_database_url,
    google_secret_manager_secret_version.staging_identity_token_signing_key,
  ]

  lifecycle {
    # Terraform does not evaluate this for a destroy, so a release recorded
    # before web_base_url existed can still be cleaned up.
    precondition {
      condition     = var.web_base_url != null
      error_message = "web_base_url is required: the staging Web password sign-in flow needs its governed public origin (ODP_WEB_BASE_URL)."
    }
  }
}

# --- Cloud Scheduler Trigger (Starts Paused) ---

resource "google_cloud_scheduler_job" "staging_worker_trigger" {
  project     = var.project_id
  name        = "${local.name_prefix}-worker-trigger"
  description = substr("Release-scoped ephemeral staging worker trigger (starts paused, TTL ${var.ttl_hours}h). ${local.ownership_description}", 0, 256)
  schedule    = "*/15 * * * *"
  time_zone   = "UTC"
  paused      = true
  region      = var.region

  depends_on = [
    terraform_data.staging_ownership,
    google_cloud_run_v2_service_iam_member.staging_worker_invokes_api,
  ]

  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.staging_api.uri}/api/v1/jobs/trigger"

    headers = {
      "X-Tenant-Id" = local.tenant_id
    }

    oidc_token {
      service_account_email = google_service_account.staging_worker.email
      audience              = google_cloud_run_v2_service.staging_api.uri
    }
  }
}

# --- Release-scoped one-shot Cloud Run Jobs ---
#
# Terraform owns the immutable job definitions. The lifecycle verifier is the
# only caller that executes them with `gcloud run jobs execute`; no second
# workflow or deploy wrapper may create a parallel job path. Migration uses
# the same worker image digest recorded in the release manifest, which keeps
# the build-once handoff exact without introducing a rebuild.

resource "google_cloud_run_v2_job" "staging_migration" {
  project  = var.project_id
  name     = local.migration_job_name
  location = var.region
  labels   = merge(local.resource_labels, { "oday-runtime" = "migration" })

  template {
    template {
      service_account = google_service_account.staging_runtime.email
      timeout         = "1800s"
      max_retries     = 0

      vpc_access {
        network_interfaces {
          network    = var.network_name
          subnetwork = var.subnetwork_name
        }
        # Jobs use the same controlled VPC egress policy as the services.
        egress = "ALL_TRAFFIC"
      }

      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [var.cloud_sql_connection_name]
        }
      }

      containers {
        image   = var.worker_image
        command = ["python"]
        args    = ["product_ops/deployment/cloud_run_job_entrypoint.py", "migrate"]

        env {
          name  = "ODAY_EXPECTED_DATABASE"
          value = local.database_name
        }
        env {
          name  = "ODAY_EXPECTED_DB_USER"
          value = local.database_user
        }
        env {
          name  = "ODAY_RELEASE_SHA"
          value = var.candidate_sha
        }
        env {
          name  = "ODP_RELEASE_MANIFEST_DIGEST"
          value = var.manifest_digest
        }
        env {
          name  = "ODP_DEPLOY_ENV"
          value = "staging"
        }
        dynamic "env" {
          for_each = local.audit_runtime_env
          content {
            name  = env.key
            value = env.value
          }
        }
        env {
          name  = "ODP_RELEASE_PROFILE"
          value = var.release_profile
        }
        env {
          name  = "ODP_TENANT_ID"
          value = local.tenant_id
        }
        env {
          name  = "ODP_SCHEDULED_INGESTION_TENANT_ID"
          value = local.tenant_id
        }
        env {
          name  = "ODP_EXTERNAL_PROVIDER_MODE"
          value = "disabled"
        }
        env {
          name  = "ODP_DATA_BINDING_MODE"
          value = "live"
        }
        env {
          name  = "ODP_REQUIRE_LIVE_DATA"
          value = "true"
        }
        env {
          name  = "ODP_PERSISTENCE"
          value = "postgresql"
        }
        env {
          name  = "ODP_OBJECT_STORE"
          value = "gcs"
        }
        env {
          name  = "ODP_SOURCE_SNAPSHOT_BUCKET"
          value = google_storage_bucket.staging_data.name
        }
        env {
          name  = "ODP_MODEL_ARTIFACT_BUCKET"
          value = google_storage_bucket.staging_data.name
        }
        env {
          name  = "ODP_STAGING_RELEASE_ID"
          value = var.release_id
        }

        env {
          name = "ODAY_DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.staging_database_url.secret_id
              version = google_secret_manager_secret_version.staging_database_url.version
            }
          }
        }
      }
    }
  }

  # The lifecycle applies this job alone (-target) and runs it before the rest
  # of the release, so everything it needs to reach the database is listed.
  depends_on = [
    google_storage_bucket_iam_member.staging_audit_access,
    google_service_account_iam_member.staging_audit_token,
    google_project_iam_member.staging_runtime_cloudsql,
    google_secret_manager_secret_iam_member.staging_runtime_db_url,
    google_secret_manager_secret_version.staging_database_url,
    google_service_account_iam_member.deployer_sa_user_runtime,
  ]
}

resource "google_cloud_run_v2_job" "staging_worker" {
  project  = var.project_id
  name     = local.worker_job_name
  location = var.region
  labels   = merge(local.resource_labels, { "oday-runtime" = "worker" })

  template {
    template {
      service_account = google_service_account.staging_runtime.email
      timeout         = "900s"
      max_retries     = 3

      vpc_access {
        network_interfaces {
          network    = var.network_name
          subnetwork = var.subnetwork_name
        }
        # Jobs use the same controlled VPC egress policy as the services.
        egress = "ALL_TRAFFIC"
      }

      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [var.cloud_sql_connection_name]
        }
      }

      containers {
        image   = var.worker_image
        command = ["python"]
        args    = ["product_ops/deployment/cloud_run_job_entrypoint.py", "worker", "--max-jobs", "1", "--require-job"]

        env {
          name  = "ODAY_RELEASE_SHA"
          value = var.candidate_sha
        }
        env {
          name  = "ODP_RELEASE_MANIFEST_DIGEST"
          value = var.manifest_digest
        }
        env {
          name  = "ODP_DEPLOY_ENV"
          value = "staging"
        }
        dynamic "env" {
          for_each = local.audit_runtime_env
          content {
            name  = env.key
            value = env.value
          }
        }
        env {
          name  = "ODP_RELEASE_PROFILE"
          value = var.release_profile
        }
        env {
          name  = "ODP_TENANT_ID"
          value = local.tenant_id
        }
        env {
          name  = "ODP_SCHEDULED_INGESTION_TENANT_ID"
          value = local.tenant_id
        }
        env {
          name  = "ODP_EXTERNAL_PROVIDER_MODE"
          value = "disabled"
        }
        env {
          name  = "ODP_DATA_BINDING_MODE"
          value = "live"
        }
        env {
          name  = "ODP_REQUIRE_LIVE_DATA"
          value = "true"
        }
        env {
          name  = "ODP_PERSISTENCE"
          value = "postgresql"
        }
        env {
          name  = "ODP_OBJECT_STORE"
          value = "gcs"
        }
        env {
          name  = "ODP_SOURCE_SNAPSHOT_BUCKET"
          value = google_storage_bucket.staging_data.name
        }
        env {
          name  = "ODP_MODEL_ARTIFACT_BUCKET"
          value = google_storage_bucket.staging_data.name
        }
        env {
          name  = "ODP_STAGING_RELEASE_ID"
          value = var.release_id
        }

        env {
          name = "ODAY_DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.staging_database_url.secret_id
              version = google_secret_manager_secret_version.staging_database_url.version
            }
          }
        }
      }
    }
  }

  depends_on = [
    google_storage_bucket_iam_member.staging_audit_access,
    google_service_account_iam_member.staging_audit_token,
    google_project_iam_member.staging_runtime_cloudsql,
    google_secret_manager_secret_iam_member.staging_runtime_db_url,
    google_secret_manager_secret_version.staging_database_url,
  ]
}

resource "google_cloud_run_v2_job" "staging_scheduler" {
  project  = var.project_id
  name     = local.scheduler_job_name
  location = var.region
  labels   = merge(local.resource_labels, { "oday-runtime" = "scheduler" })

  template {
    template {
      service_account = google_service_account.staging_runtime.email
      timeout         = "600s"
      max_retries     = 0

      vpc_access {
        network_interfaces {
          network    = var.network_name
          subnetwork = var.subnetwork_name
        }
        # Jobs use the same controlled VPC egress policy as the services.
        egress = "ALL_TRAFFIC"
      }

      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [var.cloud_sql_connection_name]
        }
      }

      containers {
        image   = var.scheduler_image
        command = ["python"]
        args    = ["product_ops/deployment/cloud_run_job_entrypoint.py", "scheduler"]

        env {
          name  = "ODAY_RELEASE_SHA"
          value = var.candidate_sha
        }
        env {
          name  = "ODP_RELEASE_MANIFEST_DIGEST"
          value = var.manifest_digest
        }
        env {
          name  = "ODP_DEPLOY_ENV"
          value = "staging"
        }
        dynamic "env" {
          for_each = local.audit_runtime_env
          content {
            name  = env.key
            value = env.value
          }
        }
        env {
          name  = "ODP_RELEASE_PROFILE"
          value = var.release_profile
        }
        env {
          name  = "ODP_TENANT_ID"
          value = local.tenant_id
        }
        env {
          name  = "ODP_SCHEDULED_INGESTION_TENANT_ID"
          value = local.tenant_id
        }
        env {
          name  = "ODP_EXTERNAL_PROVIDER_MODE"
          value = "disabled"
        }
        env {
          name  = "ODP_DATA_BINDING_MODE"
          value = "live"
        }
        env {
          name  = "ODP_REQUIRE_LIVE_DATA"
          value = "true"
        }
        env {
          name  = "ODP_PERSISTENCE"
          value = "postgresql"
        }
        env {
          name  = "ODP_OBJECT_STORE"
          value = "gcs"
        }
        env {
          name  = "ODP_SOURCE_SNAPSHOT_BUCKET"
          value = google_storage_bucket.staging_data.name
        }
        env {
          name  = "ODP_MODEL_ARTIFACT_BUCKET"
          value = google_storage_bucket.staging_data.name
        }
        env {
          name  = "ODP_STAGING_RELEASE_ID"
          value = var.release_id
        }

        env {
          name = "ODAY_DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.staging_database_url.secret_id
              version = google_secret_manager_secret_version.staging_database_url.version
            }
          }
        }
      }
    }
  }

  depends_on = [
    google_storage_bucket_iam_member.staging_audit_access,
    google_service_account_iam_member.staging_audit_token,
    google_project_iam_member.staging_runtime_cloudsql,
    google_secret_manager_secret_iam_member.staging_runtime_db_url,
    google_secret_manager_secret_version.staging_database_url,
  ]
}

# The product's deployment-only first-administrator bootstrap, run once by the
# live_e2e_gate verify stage before the gate signs in. It is a no-op when an
# active account already exists (a verify rerun), never resets a password and
# writes the identity.account.bootstrap audit event in the same transaction.
resource "google_cloud_run_v2_job" "staging_admin_bootstrap" {
  project  = var.project_id
  name     = local.admin_bootstrap_job_name
  location = var.region
  labels   = merge(local.resource_labels, { "oday-runtime" = "admin-bootstrap" })

  template {
    template {
      service_account = google_service_account.staging_runtime.email
      timeout         = "300s"
      max_retries     = 0

      vpc_access {
        network_interfaces {
          network    = var.network_name
          subnetwork = var.subnetwork_name
        }
        # Jobs use the same controlled VPC egress policy as the services.
        egress = "ALL_TRAFFIC"
      }

      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [var.cloud_sql_connection_name]
        }
      }

      containers {
        image   = var.worker_image
        command = ["python"]
        args    = ["-m", "shared.identity.bootstrap"]

        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }

        env {
          name  = "ODAY_RELEASE_SHA"
          value = var.candidate_sha
        }
        env {
          name  = "ODP_RELEASE_MANIFEST_DIGEST"
          value = var.manifest_digest
        }
        env {
          name  = "ODP_DEPLOY_ENV"
          value = "staging"
        }
        dynamic "env" {
          for_each = local.audit_runtime_env
          content {
            name  = env.key
            value = env.value
          }
        }
        env {
          name  = "ODP_RELEASE_PROFILE"
          value = var.release_profile
        }
        env {
          name  = "ODP_IDENTITY_BOOTSTRAP_TENANT_ID"
          value = local.tenant_id
        }
        env {
          name  = "ODP_IDENTITY_BOOTSTRAP_USERNAME"
          value = local.admin_username
        }
        env {
          name  = "ODP_IDENTITY_BOOTSTRAP_EMAIL"
          value = local.admin_email
        }
        env {
          name  = "ODP_IDENTITY_BOOTSTRAP_DISPLAY_NAME"
          value = "Staging release administrator"
        }
        env {
          name  = "ODP_IDENTITY_BOOTSTRAP_EXPIRES_AT"
          value = local.admin_bootstrap_expires_at
        }
        env {
          name = "ODP_IDENTITY_BOOTSTRAP_SECRET"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.staging_admin_initial.secret_id
              version = google_secret_manager_secret_version.staging_admin_initial.version
            }
          }
        }
        env {
          name = "ODAY_DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.staging_database_url.secret_id
              version = google_secret_manager_secret_version.staging_database_url.version
            }
          }
        }
      }
    }
  }

  depends_on = [
    google_storage_bucket_iam_member.staging_audit_access,
    google_service_account_iam_member.staging_audit_token,
    google_project_iam_member.staging_runtime_cloudsql,
    google_secret_manager_secret_iam_member.staging_runtime_db_url,
    google_secret_manager_secret_iam_member.staging_runtime_admin_initial,
    google_secret_manager_secret_version.staging_database_url,
    google_secret_manager_secret_version.staging_admin_initial,
  ]
}
