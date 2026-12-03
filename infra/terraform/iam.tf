data "google_secret_manager_secret" "external_runtime" {
  for_each = local.external_runtime_secret_refs

  project   = var.project_id
  secret_id = each.value.secret_id

  depends_on = [google_project_service.required]
}

data "google_secret_manager_secret" "web_oidc_client" {
  for_each = local.web_oidc_secret_refs

  project   = var.project_id
  secret_id = each.value.secret_id

  depends_on = [google_project_service.required]
}

data "google_secret_manager_secret" "identity_token_signing_key" {
  for_each = local.identity_token_secret_refs

  project   = var.project_id
  secret_id = each.value.secret_id

  depends_on = [google_project_service.required]
}

resource "google_project_iam_member" "runtime_cloud_sql_client" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_secret_manager_secret_iam_member" "runtime_database_url" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.database_url.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_secret_manager_secret_iam_member" "runtime_cursor_signing_key" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.cursor_signing_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_secret_manager_secret_iam_member" "runtime_external_secrets" {
  for_each = data.google_secret_manager_secret.external_runtime

  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_secret_manager_secret_iam_member" "web_session_secret" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.web_session_secret.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.web.email}"
}

resource "google_project_iam_member" "web_cloud_sql_client" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.web.email}"
}

resource "google_secret_manager_secret_iam_member" "web_database_url" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.database_url.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.web.email}"
}

resource "google_secret_manager_secret_iam_member" "web_oidc_client_secret" {
  for_each = data.google_secret_manager_secret.web_oidc_client

  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.web.email}"
}

resource "google_secret_manager_secret_iam_member" "api_identity_token_signing_key" {
  for_each = data.google_secret_manager_secret.identity_token_signing_key

  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_secret_manager_secret_iam_member" "web_identity_token_signing_key" {
  for_each = data.google_secret_manager_secret.identity_token_signing_key

  project   = var.project_id
  secret_id = each.value.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.web.email}"
}

resource "google_storage_bucket_iam_member" "runtime_artifact_objects" {
  bucket = google_storage_bucket.artifacts.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_storage_bucket_iam_member" "runtime_snapshot_objects" {
  bucket = google_storage_bucket.source_snapshots.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.runtime.email}"
}

# --- Workload Identity Federation (WIF) & Deployer Identity ---

resource "google_service_account" "github_deployer" {
  account_id   = "github-deployer"
  display_name = "GitHub Actions Deployment Service Account"
  description  = "CI/CD deployment service account for GitHub Actions WIF impersonation."

  depends_on = [google_project_service.required]
}

resource "google_iam_workload_identity_pool" "github_actions" {
  workload_identity_pool_id = "github-actions"
  display_name              = "GitHub Actions Pool"
  description               = "Workload Identity Pool for GitHub Actions CI/CD workflows."

  depends_on = [google_project_service.required]
}

resource "google_iam_workload_identity_pool_provider" "odayplus" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github_actions.workload_identity_pool_id
  workload_identity_pool_provider_id = "odayplus"
  display_name                       = "GitHub Actions Provider"
  description                        = "OIDC identity provider for GitHub Actions."

  # Keep the claim mapping on the existing production provider when adopting it.
  attribute_mapping = merge(
    {
      "google.subject"       = "assertion.sub"
      "attribute.repository" = "assertion.repository"
      "attribute.actor"      = "assertion.actor"
    },
    local.is_prod ? tomap({ "attribute.ref" = "assertion.ref" }) : tomap({ "attribute.aud" = "assertion.aud" }),
  )

  attribute_condition = "assertion.repository == 'alfloop-dev/odayplus'"

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "github_deployer_wif" {
  service_account_id = google_service_account.github_deployer.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github_actions.name}/attribute.repository/alfloop-dev/odayplus"
}

# Per environment. Dev keeps oday-dev-smoke-operator (and title("dev") keeps its
# display name); production resolves to the hand-made oday-prod-smoke-operator
# that ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT names, adopted below.
resource "google_service_account" "smoke_operator" {
  account_id   = "${local.name_prefix}-smoke-operator"
  display_name = "ODay ${title(var.environment)} Smoke Operator Service Account"
  description  = "Short-lived operator identity for post-deploy smoke and live E2E verification."

  depends_on = [google_project_service.required]
}

resource "google_service_account_iam_member" "github_deployer_token_creator_smoke_operator" {
  service_account_id = google_service_account.smoke_operator.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.github_deployer.email}"
}

resource "google_project_iam_member" "github_deployer_run_admin" {
  project = var.project_id
  role    = "roles/run.admin"
  member  = "serviceAccount:${google_service_account.github_deployer.email}"
}

resource "google_project_iam_member" "github_deployer_cloudscheduler_admin" {
  project = var.project_id
  role    = "roles/cloudscheduler.admin"
  member  = "serviceAccount:${google_service_account.github_deployer.email}"
}

resource "google_project_iam_member" "github_deployer_cloudsql_client" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.github_deployer.email}"
}

# The deploy script proves sources-off egress by reading the candidate worker
# job's runtime receipt back from Cloud Logging (`gcloud logging read`).
resource "google_project_iam_member" "github_deployer_logging_viewer" {
  project = var.project_id
  role    = "roles/logging.viewer"
  member  = "serviceAccount:${google_service_account.github_deployer.email}"
}

resource "google_artifact_registry_repository_iam_member" "github_deployer_ar_writer" {
  project    = var.project_id
  location   = var.region
  repository = var.artifact_registry_repository
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.github_deployer.email}"
}

resource "google_service_account_iam_member" "github_deployer_sa_user_runtime" {
  service_account_id = google_service_account.runtime.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.github_deployer.email}"
}

resource "google_service_account_iam_member" "github_deployer_sa_user_web" {
  service_account_id = google_service_account.web.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.github_deployer.email}"
}

resource "google_service_account_iam_member" "github_deployer_sa_user_worker" {
  service_account_id = google_service_account.worker.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.github_deployer.email}"
}

# --- Production github-deployer pre-migration Cloud SQL backup & target readback ---
#
# deploy-dev.yml takes an on-demand backup of GCP_CLOUD_SQL_INSTANCE and reads
# it back SUCCESSFUL before production migrations (ODP-PROD-DEPLOY-SAFETY-001
# README §4.1), and validate_cloud_run_live_deployment.py reads back the target
# database and instance user inventory before backup, migration and traffic
# switch (#1783 W1). roles/cloudsql.client carries none of these permissions and
# roles/cloudsql.editor could also reconfigure the instance, so the deployer
# gets only backups create/get/list plus read-only instances.get, databases.get
# and users.list. Production only.
resource "google_project_iam_custom_role" "production_deployer_sql_backup" {
  count = local.is_prod ? 1 : 0

  project     = var.project_id
  role_id     = "prodDeployerSqlBackup"
  title       = "Production deployer pre-migration Cloud SQL backup"
  description = "deploy-dev.yml creates and reads back an on-demand Cloud SQL backup and verifies the target database and user inventory before production migrations"
  permissions = [
    "cloudsql.backupRuns.create",
    "cloudsql.backupRuns.get",
    "cloudsql.backupRuns.list",
    "cloudsql.databases.get",
    "cloudsql.instances.get",
    "cloudsql.users.list",
  ]
  stage = "GA"
}

resource "google_project_iam_member" "production_deployer_sql_backup" {
  count = local.is_prod ? 1 : 0

  project = var.project_id
  role    = google_project_iam_custom_role.production_deployer_sql_backup[0].name
  member  = "serviceAccount:${google_service_account.github_deployer.email}"
}

# --- Production adoption of hand-made objects declared above ---
#
# The production project (odayplus-prod-20260826, read back 2026-11-20) already
# holds objects under the names this stack declares: the WIF deployer, its pool
# and provider, the runtime and smoke identities the deploy path uses
# (ODP_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT / ODP_OPERATOR_SMOKE_SERVICE_ACCOUNT),
# and the database URL and Web session secrets (user-managed asia-east1
# replication, as declared). As for the staging deployer write-back below,
# import blocks adopt them so the first full apply updates them in place
# instead of failing with 409. IAM *_member grants need no import: adding a
# member that is already bound is a no-op. The hand-made Cloud SQL instance
# oday-prod-sql is deliberately not adopted (checks.tf). Dev and staging plan
# none of this (empty for_each).
import {
  for_each = local.is_prod ? toset(["github-deployer"]) : toset([])
  to       = google_service_account.github_deployer
  id       = "projects/${var.project_id}/serviceAccounts/${each.value}@${var.project_id}.iam.gserviceaccount.com"
}

import {
  for_each = local.is_prod ? toset(["${local.name_prefix}-runtime"]) : toset([])
  to       = google_service_account.runtime
  id       = "projects/${var.project_id}/serviceAccounts/${each.value}@${var.project_id}.iam.gserviceaccount.com"
}

import {
  for_each = local.is_prod ? toset(["${local.name_prefix}-smoke-operator"]) : toset([])
  to       = google_service_account.smoke_operator
  id       = "projects/${var.project_id}/serviceAccounts/${each.value}@${var.project_id}.iam.gserviceaccount.com"
}

import {
  for_each = local.is_prod ? toset(["github-actions"]) : toset([])
  to       = google_iam_workload_identity_pool.github_actions
  id       = "projects/${var.project_id}/locations/global/workloadIdentityPools/${each.value}"
}

import {
  for_each = local.is_prod ? toset(["github-actions/providers/odayplus"]) : toset([])
  to       = google_iam_workload_identity_pool_provider.odayplus
  id       = "projects/${var.project_id}/locations/global/workloadIdentityPools/${each.value}"
}

import {
  for_each = local.is_prod ? toset(["${local.name_prefix}-database-url"]) : toset([])
  to       = google_secret_manager_secret.database_url
  id       = "projects/${var.project_id}/secrets/${each.value}"
}

import {
  for_each = local.is_prod ? toset(["${local.name_prefix}-web-session-secret"]) : toset([])
  to       = google_secret_manager_secret.web_session_secret
  id       = "projects/${var.project_id}/secrets/${each.value}"
}

# --- Staging github-deployer grants for the ephemeral staging lifecycle ---
#
# product_ops/deployment/staging_lifecycle.py creates and destroys every
# release through modules/ephemeral_staging as the WIF github-deployer. The
# project-level grants below adopt the live roles and bindings on the staging
# project (odayplus-runtime-20260825, including stagingLifecycleSqlUsers read
# back 2026-11-20 and stagingRestoreRehearsalList read back 2026-12-02 verbatim)
# and declare the remaining release and rehearsal custom roles without widening
# the adopted live roles.
#
# The staging foundation state is a targeted subset that does not hold
# google_service_account.github_deployer, so these resources name the deployer
# by email and reference no other resource: a targeted apply touches only them.
# The import blocks adopt the bindings and roles recorded as live. Dev and
# prod plan none of this (empty for_each).

locals {
  staging_deployer_enabled = var.environment == "staging"
  staging_deployer_member  = "serviceAccount:github-deployer@${var.project_id}.iam.gserviceaccount.com"

  staging_deployer_custom_roles = local.staging_deployer_enabled ? {
    stagingLifecycleSqlUsers = {
      title       = "Staging lifecycle SQL databases and users"
      description = "ephemeral_staging creates and deletes the release database and user; Cloud SQL database/user APIs ignore instance-name IAM conditions"
      permissions = [
        "cloudsql.databases.create",
        "cloudsql.databases.delete",
        "cloudsql.databases.get",
        "cloudsql.databases.list",
        "cloudsql.databases.update",
        "cloudsql.instances.export",
        "cloudsql.instances.get",
        "cloudsql.instances.import",
        "cloudsql.users.create",
        "cloudsql.users.delete",
        "cloudsql.users.get",
        "cloudsql.users.list",
        "cloudsql.users.update",
      ]
      live = true
    }
    stagingWebLbAttach = {
      title       = "Staging Web load balancer release attach"
      description = "staging_lifecycle.py creates/deletes the release Web serverless NEG, moves it on/off the oday-staging-web-lb backend service and reads back the forwarding rule, HTTPS proxy, SSL policy and managed certificate"
      permissions = [
        "compute.backendServices.get",
        "compute.backendServices.list",
        "compute.backendServices.update",
        "compute.globalForwardingRules.get",
        "compute.globalOperations.get",
        "compute.regionNetworkEndpointGroups.create",
        "compute.regionNetworkEndpointGroups.delete",
        "compute.regionNetworkEndpointGroups.get",
        "compute.regionNetworkEndpointGroups.use",
        "compute.regionOperations.get",
        "compute.sslCertificates.get",
        "compute.sslPolicies.get",
        "compute.targetHttpsProxies.get",
      ]
      live = false
    }
    stagingRestoreRehearsalList = {
      title       = "Staging restore rehearsal SQL instance list"
      description = "staging_lifecycle.py lists project Cloud SQL instance names to reject foreign oday-rst- rehearsal instances; Cloud SQL instances.list is project-scoped"
      permissions = [
        "cloudsql.instances.list",
      ]
      # Adopted verbatim from odayplus-runtime-20260825 (read back 2026-12-02)
      # with its unconditional github-deployer binding; keep title, description,
      # and permissions unchanged so import never mutates the live role. Other
      # staging projects create the role and binding.
      live = var.project_id == "odayplus-runtime-20260825"
    }
    stagingRestoreRehearsalAb = {
      title       = "Staging isolated A/B restore rehearsal"
      description = "staging_lifecycle.py W3 isolated A->B backup/restore rehearsal and cleanup-restore-ab operate only on oday-rst- rehearsal instances and their backups"
      permissions = [
        "cloudsql.backupRuns.create",
        "cloudsql.backupRuns.delete",
        "cloudsql.backupRuns.get",
        "cloudsql.backupRuns.list",
        "cloudsql.instances.delete",
        "cloudsql.instances.restoreBackup",
      ]
      live = false
    }
  } : {}

  staging_deployer_custom_role_conditions = local.staging_deployer_enabled ? {
    stagingRestoreRehearsalAb = {
      title       = "staging-restore-rehearsal-ab-only"
      description = "staging_lifecycle.py W3 isolated A->B restore rehearsal and cleanup-restore-ab touch only oday-rst- instances and backups"
      expression  = "(resource.type == \"sqladmin.googleapis.com/Instance\" || resource.type == \"sqladmin.googleapis.com/BackupRun\") && resource.name.startsWith(\"projects/${var.project_id}/instances/oday-rst-\")"
    }
  } : {}

  staging_deployer_predefined_roles = local.staging_deployer_enabled ? toset([
    "roles/compute.networkViewer",
    "roles/iam.serviceAccountAdmin",
    "roles/iam.serviceAccountUser",
    "roles/pubsub.admin",
    "roles/secretmanager.admin",
    "roles/serviceusage.serviceUsageConsumer",
    "roles/storage.admin",
  ]) : toset([])

  # ephemeral_staging grants the release runtime SA roles/cloudsql.client at
  # project level; the deployer may grant nothing else.
  staging_deployer_conditional_iam_admin = local.staging_deployer_enabled ? {
    "staging-lifecycle-cloudsql-client-only" = {
      description = "ephemeral_staging grants only roles/cloudsql.client to the release runtime SA"
      expression  = "api.getAttribute('iam.googleapis.com/modifiedGrantsByRole', []).hasOnly(['roles/cloudsql.client'])"
    }
  } : {}
}

resource "google_project_iam_custom_role" "staging_deployer" {
  for_each = local.staging_deployer_custom_roles

  project     = var.project_id
  role_id     = each.key
  title       = each.value.title
  description = each.value.description
  permissions = each.value.permissions
  stage       = "GA"
}

resource "google_project_iam_member" "staging_deployer_custom" {
  for_each = local.staging_deployer_custom_roles

  project = var.project_id
  role    = google_project_iam_custom_role.staging_deployer[each.key].name
  member  = local.staging_deployer_member

  dynamic "condition" {
    for_each = contains(keys(local.staging_deployer_custom_role_conditions), each.key) ? [local.staging_deployer_custom_role_conditions[each.key]] : []
    content {
      title       = condition.value.title
      description = condition.value.description
      expression  = condition.value.expression
    }
  }
}

resource "google_project_iam_member" "staging_deployer_predefined" {
  for_each = local.staging_deployer_predefined_roles

  project = var.project_id
  role    = each.value
  member  = local.staging_deployer_member
}

resource "google_project_iam_member" "staging_deployer_project_iam_admin" {
  for_each = local.staging_deployer_conditional_iam_admin

  project = var.project_id
  role    = "roles/resourcemanager.projectIamAdmin"
  member  = local.staging_deployer_member

  condition {
    title       = each.key
    description = each.value.description
    expression  = each.value.expression
  }
}

import {
  for_each = { for name, role in local.staging_deployer_custom_roles : name => role if role.live }
  to       = google_project_iam_custom_role.staging_deployer[each.key]
  id       = "projects/${var.project_id}/roles/${each.key}"
}

import {
  for_each = { for name, role in local.staging_deployer_custom_roles : name => role if role.live }
  to       = google_project_iam_member.staging_deployer_custom[each.key]
  id       = "${var.project_id} projects/${var.project_id}/roles/${each.key} ${local.staging_deployer_member}"
}

import {
  for_each = local.staging_deployer_predefined_roles
  to       = google_project_iam_member.staging_deployer_predefined[each.key]
  id       = "${var.project_id} ${each.key} ${local.staging_deployer_member}"
}

import {
  for_each = local.staging_deployer_conditional_iam_admin
  to       = google_project_iam_member.staging_deployer_project_iam_admin[each.key]
  id       = "${var.project_id} roles/resourcemanager.projectIamAdmin ${local.staging_deployer_member} ${each.key}"
}
