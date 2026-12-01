resource "random_password" "database" {
  length  = 48
  special = false

  keepers = {
    instance = module.runtime_foundation.cloud_sql_instance_name
    user     = var.database_user
  }
}

resource "google_sql_database" "app" {
  name     = var.database_name
  instance = module.runtime_foundation.cloud_sql_instance_name
}

resource "google_sql_user" "app" {
  name     = var.database_user
  instance = module.runtime_foundation.cloud_sql_instance_name
  password = random_password.database.result
}

resource "google_secret_manager_secret" "database_url" {
  secret_id = "${local.name_prefix}-database-url"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  labels = local.labels

  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret_version" "database_url" {
  secret = google_secret_manager_secret.database_url.id
  secret_data = join("", [
    "postgresql://",
    var.database_user,
    ":",
    random_password.database.result,
    "@/",
    var.database_name,
    "?host=/cloudsql/",
    module.runtime_foundation.cloud_sql_instance_connection_name,
  ])

  depends_on = [
    google_sql_database.app,
    google_sql_user.app,
  ]
}

# --- #1783 recovery baseline (production only) ---
#
# Driver contract 7297226869 §1, owner decision (a) 2026-12-01: the new
# baseline is a new database and its own built-in user on the existing
# instance, reached through a new numeric version of the existing database URL
# secret. Everything above stays as it is: google_sql_database.app,
# google_sql_user.app, random_password.database and
# google_secret_manager_secret_version.database_url keep their addresses and
# arguments, so the old database, user and secret versions plan no change.
# A new secret version does not disable the earlier ones.
#
# Production state ownership is not inferred from this repo (prod.backend.hcl
# is external). It rests on the driver's read-only state readback, #1783
# comment 7298016489 (2026-12-01): gs://odayplus-prod-20260826-tfstate/
# oday-plus/prod/default.tfstate, sha256 6a40c3fc...dede5, serial 11, lineage
# dc3b7dbe-bf0a-ce1e-f40e-2c4a1624b9e4, holds
# module.runtime_foundation.google_sql_database_instance.primary
# (oday-prod-foundation-sql), google_sql_database.app (oday),
# google_sql_user.app (oday_app), google_secret_manager_secret.database_url
# (oday-prod-database-url) and google_secret_manager_secret_version.database_url
# (versions/2), and live matched. Secret version 1 is live but outside state, so
# terraform never manages it. The empty-state contract plans prove only that
# these blocks are unchanged; before apply the driver runs a credentialed plan
# against that state and accepts create-only.
#
# Every baseline object is ABANDON on destroy: unsetting baseline_database,
# or replacing one of these, only drops it from state. Nothing here can drop
# the database, remove the user or destroy/disable a secret version.
locals {
  baseline_database_enabled = var.baseline_database != null
}

resource "random_password" "baseline_database" {
  count = local.baseline_database_enabled ? 1 : 0

  length  = 48
  special = false

  keepers = {
    instance = module.runtime_foundation.cloud_sql_instance_name
    user     = var.baseline_database.user
  }
}

resource "google_sql_database" "baseline" {
  count = local.baseline_database_enabled ? 1 : 0

  name            = var.baseline_database.name
  instance        = module.runtime_foundation.cloud_sql_instance_name
  deletion_policy = "ABANDON"

  lifecycle {
    precondition {
      condition     = local.is_prod
      error_message = "baseline_database is the production #1783 recovery baseline; dev and staging leave it unset."
    }
    precondition {
      condition     = var.baseline_database.name != var.database_name && var.baseline_database.user != var.database_user
      error_message = "baseline_database must name a new database and a new user, never database_name or database_user."
    }
  }
}

resource "google_sql_user" "baseline" {
  count = local.baseline_database_enabled ? 1 : 0

  name            = var.baseline_database.user
  instance        = module.runtime_foundation.cloud_sql_instance_name
  password        = random_password.baseline_database[0].result
  deletion_policy = "ABANDON"

  depends_on = [google_sql_database.baseline]
}

resource "google_secret_manager_secret_version" "database_url_baseline" {
  count = local.baseline_database_enabled ? 1 : 0

  secret = google_secret_manager_secret.database_url.id
  secret_data = join("", [
    "postgresql://",
    var.baseline_database.user,
    ":",
    random_password.baseline_database[0].result,
    "@/",
    var.baseline_database.name,
    "?host=/cloudsql/",
    module.runtime_foundation.cloud_sql_instance_connection_name,
  ])
  deletion_policy = "ABANDON"

  depends_on = [
    google_sql_database.baseline,
    google_sql_user.baseline,
  ]
}

resource "random_password" "cursor_signing_key" {
  length  = 64
  special = false
}

resource "google_secret_manager_secret" "cursor_signing_key" {
  secret_id = "${local.name_prefix}-intake-cursor-signing-key"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  labels = local.labels

  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret_version" "cursor_signing_key" {
  secret      = google_secret_manager_secret.cursor_signing_key.id
  secret_data = random_password.cursor_signing_key.result
}

resource "random_password" "web_session_secret" {
  length  = 64
  special = false
}

resource "google_secret_manager_secret" "web_session_secret" {
  secret_id = "${local.name_prefix}-web-session-secret"

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  labels = local.labels

  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret_version" "web_session_secret" {
  secret      = google_secret_manager_secret.web_session_secret.id
  secret_data = random_password.web_session_secret.result
}
