variable "project_id" {
  type        = string
  description = "GCP project id for staging resources."

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project id."
  }
}

variable "region" {
  type        = string
  description = "GCP region for regional resources."
  default     = "asia-east1"
}

variable "web_base_url" {
  type        = string
  description = "Governed public HTTPS origin of the staging Web (ODP_WEB_BASE_URL), written by staging_lifecycle.py. The Web password sign-in flow redirects to it and sets its host-only session cookie there, so creating or updating the Web service refuses a null value. Null is accepted only so a release created before this input existed can still be destroyed from its recorded tfvars."
  default     = null

  validation {
    condition     = var.web_base_url == null || can(regex("^https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.web_base_url))
    error_message = "web_base_url must be a bare https origin (scheme and lowercase host only, no port, path, query or trailing slash)."
  }
}

variable "release_id" {
  type        = string
  description = "Unique release identifier scoping all ephemeral staging resources."

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$", var.release_id))
    error_message = "release_id must match the release manifest identifier pattern."
  }
}

variable "audit_worm" {
  type = object({
    foundation_sink_uri = string
    recovery_get_role   = string
  })
  description = "Protected Full Staging Foundation audit outputs. Null keeps earlier Terraform state available for cleanup."
  default     = null
}

variable "candidate_sha" {
  type        = string
  description = "Exact 40-character lowercase git SHA deployed in this staging release."

  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.candidate_sha))
    error_message = "candidate_sha must be a full 40-character lowercase git commit SHA."
  }
}

variable "manifest_digest" {
  type        = string
  description = "SHA-256 digest of the immutable release manifest."

  validation {
    condition     = can(regex("^sha256:[0-9a-f]{64}$", var.manifest_digest))
    error_message = "manifest_digest must be sha256:<64 lowercase hex>."
  }
}

variable "api_image" {
  type        = string
  description = "Immutable API image reference with @sha256 digest."

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.api_image))
    error_message = "api_image must use an immutable @sha256 digest."
  }
}

variable "web_image" {
  type        = string
  description = "Immutable Web image reference with @sha256 digest."

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.web_image))
    error_message = "web_image must use an immutable @sha256 digest."
  }
}

variable "worker_image" {
  type        = string
  description = "Immutable Worker image reference with @sha256 digest."

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.worker_image))
    error_message = "worker_image must use an immutable @sha256 digest."
  }
}

variable "scheduler_image" {
  type        = string
  description = "Immutable Scheduler image reference with @sha256 digest."

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.scheduler_image))
    error_message = "scheduler_image must use an immutable @sha256 digest."
  }
}

variable "ttl_hours" {
  type        = number
  description = "Maximum hours before staging resources are eligible for cleanup."
  default     = 24

  validation {
    condition     = var.ttl_hours >= 1 && var.ttl_hours <= 168
    error_message = "ttl_hours must be between 1 and 168 (7 days)."
  }
}

variable "created_at" {
  type        = string
  description = "Required fixed RFC3339 timestamp (e.g. 2026-08-24T12:00:00Z) when staging was created. Ensures idempotent Terraform applies."

  validation {
    condition     = can(regex("^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(?:\\.\\d+)?(?:Z|[+-]\\d{2}:\\d{2})$", var.created_at))
    error_message = "created_at must be an RFC3339 timestamp string (e.g. 2026-08-24T12:00:00Z)."
  }
}

variable "owner_task_id" {
  type        = string
  description = "Task ID that owns this ephemeral staging release."

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$", var.owner_task_id))
    error_message = "owner_task_id must be a non-empty task identifier."
  }
}

variable "release_profile" {
  type        = string
  description = "Release profile of the admitted manifest (ODP-CORE-OPS-RELEASE-PROFILE-001). Written to ODP_RELEASE_PROFILE so the staging runtime reports the scope it rehearses instead of defaulting to full; no default, so a missing profile fails closed."

  validation {
    condition     = can(regex("^(full|core-ops)$", var.release_profile))
    error_message = "release_profile must be full or core-ops; dev-admin and unknown profiles never run in staging."
  }
}

variable "cloud_sql_instance_name" {
  type        = string
  description = "Name of the long-lived staging Cloud SQL instance to create the release database on."
}

variable "cloud_sql_connection_name" {
  type        = string
  description = "Connection name of the long-lived staging Cloud SQL instance."
}

variable "cloud_sql_service_account_email" {
  type        = string
  default     = null
  description = "Service account of the staging Cloud SQL instance; it writes and reads the verify backup/restore drill dump in the release bucket."
}

variable "restore_rehearsal_ab_service_account_emails" {
  type        = list(string)
  default     = []
  description = "Service accounts of the two isolated W3 A/B restore rehearsal Cloud SQL instances; empty unless the A/B rehearsal input is set."
}

variable "network_name" {
  type        = string
  description = "Name of the shared staging VPC network."
}

variable "subnetwork_name" {
  type        = string
  description = "Name of the shared staging VPC subnetwork."
}

variable "kms_key_id" {
  type        = string
  description = "CMEK key id for encrypting ephemeral staging resources."
}

variable "deployer_service_account_email" {
  type        = string
  description = "Deployer service account email for IAM bindings."
}

variable "additional_labels" {
  type        = map(string)
  description = "Additional labels to merge onto ephemeral resources."
  default     = {}
}

variable "tenant_id" {
  type        = string
  description = "Release-scoped tenant identifier for staging tenant isolation. Null or empty means derive the deterministic release-scoped tenant (see local.tenant_derived); callers must not treat that as 'no tenant'."
  default     = null

  validation {
    condition     = var.tenant_id == null || var.tenant_id == "" || can(regex("^[a-z0-9][a-z0-9._-]{1,62}[a-z0-9]$", var.tenant_id))
    error_message = "tenant_id must be null, empty (derive from release_id), or a valid tenant identifier (lowercase letters, digits, '.', '_', '-')."
  }
}


