variable "project_id" {
  type        = string
  description = "GCP project id."

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project id."
  }
}

variable "region" {
  type        = string
  description = "GCP region for regional services and data residency."
  default     = "asia-east1"

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region must be a valid GCP region such as asia-east1."
  }
}

variable "environment" {
  type        = string
  description = "Deployment environment."

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be one of dev, staging, prod."
  }
}

variable "auth_mode" {
  type        = string
  description = "Authentication mode. 'local' uses password-only authentication with no OIDC dependency. 'oidc' enables full OIDC provider integration and enforces all OIDC configuration."
  default     = "local"

  validation {
    condition     = contains(["local", "oidc"], var.auth_mode)
    error_message = "auth_mode must be 'local' or 'oidc'."
  }
}

variable "labels" {
  type        = map(string)
  description = "Additional labels applied to managed resources."
  default     = {}
}

variable "release_profile" {
  type        = string
  description = "Release profile of the admitted manifest (ODP-CORE-OPS-RELEASE-PROFILE-001), as in modules/ephemeral_staging. 'full' holds production to the approved-model contract (remote HTTPS MLflow, complete AVM/forecast approval metadata, real artifact digest and URI). 'core-ops' serves no model, so only the forecast engine/model the runtime requires stay mandatory; model values are never filled with placeholders. No default, so a missing profile fails closed."

  validation {
    condition     = can(regex("^(full|core-ops)$", var.release_profile))
    error_message = "release_profile must be full or core-ops."
  }
}

variable "cloud_run_services_managed" {
  type        = bool
  description = "Whether this root stack creates and owns the API and Web Cloud Run services (cloud_run.tf) and their service-scoped invoker bindings. Set false where the Runtime Release deploy path (product_ops/deployment/deploy_cloud_run_waji.sh via .github/workflows/deploy-dev.yml) owns them -- production, by owner decision 2026-11-20 -- so a normal full apply creates no Cloud Run service. The load balancer NEGs and monitoring always name the services by local.api_service_name / local.web_service_name."
  default     = true
}

variable "cloud_run_api_service_deployed" {
  type        = bool
  description = "Where cloud_run_services_managed is false, whether the Runtime Release deploy path has created the API Cloud Run service (local.api_service_name). Cloud Monitoring's OIDC-authenticated API uptime check targets monitored_resource.type = 'cloud_run_revision', and CreateUptimeCheckConfig returns 404 NOT_FOUND until that service exists in the project. Ignored when cloud_run_services_managed is true."
  default     = false
}

variable "api_image" {
  type        = string
  description = "API container image of the Terraform-owned Cloud Run API. Required when cloud_run_services_managed is true; production requires an immutable sha256 digest."
  default     = ""

  validation {
    condition     = !can(regex("(?i)(:latest|replace_with|placeholder|changeme)", var.api_image))
    error_message = "api_image must be explicit and must not use latest or placeholder values."
  }
}

variable "web_image" {
  type        = string
  description = "Web container image of the Terraform-owned Cloud Run Web. Required when cloud_run_services_managed is true; production requires an immutable sha256 digest."
  default     = ""

  validation {
    condition     = !can(regex("(?i)(:latest|replace_with|placeholder|changeme)", var.web_image))
    error_message = "web_image must be explicit and must not use latest or placeholder values."
  }
}

variable "release_sha" {
  type        = string
  description = "Exact source commit deployed by the immutable API image."

  validation {
    condition     = can(regex("^[0-9a-f]{40}$", var.release_sha))
    error_message = "release_sha must be a full 40-character lowercase Git commit SHA."
  }
}

variable "web_base_url" {
  type        = string
  description = "Public HTTPS origin used for OIDC redirects and secure web-session cookies."
  default     = ""
}

variable "web_load_balancer_enabled" {
  type        = bool
  description = "Serve web_base_url (and api_public_host, when set) through the environment's persistent global external HTTPS Application Load Balancer: reserved static IP, Google-managed certificate and serverless NEG backends (load_balancer.tf). DNS A records for the hosts are added at the external registrar and must point at the web_load_balancer_ip output. Production requires it."
  default     = false
}

variable "api_public_host" {
  type        = string
  description = "Bare host name the load balancer routes to the IAM-only API (for example the host of ODP_PROD_API_URL). The API ingress is internal-and-load-balancer only, so this is the only external path the production live E2E gate and the API uptime check can use. Empty routes no API host. Staging must leave it empty: its API is release-scoped."
  default     = ""

  validation {
    condition     = var.api_public_host == "" || can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.api_public_host))
    error_message = "api_public_host must be empty or a bare lowercase DNS host name without scheme, port, or path."
  }
}

variable "web_oidc_client_id" {
  type        = string
  description = "OIDC client id registered for the ODay Plus web application."
  default     = ""
}

variable "web_oidc_scopes" {
  type        = string
  description = "Space-delimited OIDC scopes requested by the Web BFF."
  default     = "openid profile email"
}

variable "web_oidc_client_secret_ref" {
  type = object({
    secret_id = string
    version   = string
  })
  description = "Pinned Secret Manager reference for ODP_WEB_OIDC_CLIENT_SECRET."
  default     = null
}

variable "identity_token_signing_key_ref" {
  type = object({
    secret_id = string
    version   = string
  })
  description = "Pinned Secret Manager reference for the local Web-to-API access-token signing key. The same version is mounted into API and Web."
  default     = null
}

variable "web_invoker_members" {
  type        = set(string)
  description = "IAM members allowed to invoke the Web service. The web login surface may be public while application access remains OIDC-protected."
  default     = []
}

variable "web_min_instances" {
  type        = number
  description = "Cloud Run Web minimum instances."
  default     = 0

  validation {
    condition     = var.web_min_instances >= 0
    error_message = "web_min_instances cannot be negative."
  }
}

variable "web_max_instances" {
  type        = number
  description = "Cloud Run Web maximum instances."
  default     = 10

  validation {
    condition     = var.web_max_instances >= 1
    error_message = "web_max_instances must be at least one."
  }
}

variable "web_cpu" {
  type        = string
  description = "Cloud Run Web CPU limit."
  default     = "1"
}

variable "web_memory" {
  type        = string
  description = "Cloud Run Web memory limit."
  default     = "1Gi"
}

variable "live_data_enabled" {
  type        = bool
  description = "Enable platform snapshot and production model gates outside prod. Production always forces this on."
  default     = false
}

variable "network_cidr" {
  type        = string
  description = "Primary Direct VPC egress subnet CIDR within RFC1918 private address space."
  default     = "10.42.0.0/24"

  validation {
    condition = (
      can(cidrhost(var.network_cidr, 1))
      && can(regex("^(10\\.|172\\.(1[6-9]|2[0-9]|3[0-1])\\.|192\\.168\\.)", var.network_cidr))
    )
    error_message = "network_cidr must be a valid RFC1918 private CIDR (10.0.0.0/8, 172.16.0.0/12, or 192.168.0.0/16)."
  }
}

variable "private_service_prefix_length" {
  type        = number
  description = "Prefix length reserved for private service networking."
  default     = 16

  validation {
    condition     = var.private_service_prefix_length >= 16 && var.private_service_prefix_length <= 24
    error_message = "private_service_prefix_length must be between 16 and 24."
  }
}

variable "database_name" {
  type        = string
  description = "Canonical PostgreSQL database name."
  default     = "oday"

  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{2,62}$", var.database_name))
    error_message = "database_name must be a valid PostgreSQL identifier."
  }
}

variable "database_user" {
  type        = string
  description = "Built-in PostgreSQL runtime user. Its generated password is stored only as a sensitive Terraform value and Secret Manager version."
  default     = "oday_app"

  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{2,62}$", var.database_user))
    error_message = "database_user must be a valid PostgreSQL identifier."
  }
}

variable "baseline_database" {
  type = object({
    name = string
    user = string
  })
  description = "Production only (#1783 recovery baseline): an additional database and built-in user on the same Cloud SQL instance, with a new numeric version of the existing database URL secret pointing at them. Unset (null) declares nothing. database_name / database_user and their secret versions are never changed by it."
  default     = null

  validation {
    condition = var.baseline_database == null ? true : (
      can(regex("^[a-z][a-z0-9_]{2,62}$", var.baseline_database.name))
      && can(regex("^[a-z][a-z0-9_]{2,62}$", var.baseline_database.user))
    )
    error_message = "baseline_database name and user must be valid PostgreSQL identifiers."
  }
}

variable "cloud_sql_tier" {
  type        = string
  description = "Cloud SQL machine tier."
  default     = "db-custom-2-7680"

  validation {
    condition     = can(regex("^db-(custom-[0-9]+-[0-9]+|[a-z0-9-]+)$", var.cloud_sql_tier))
    error_message = "cloud_sql_tier must be a valid Cloud SQL tier."
  }
}

variable "cloud_sql_instance_name" {
  type        = string
  description = "Optional explicit Cloud SQL instance name for a staging foundation migration. Empty preserves the existing environment-derived name. Production must set it: the derived name oday-prod-sql belongs to the hand-made instance this stack must neither import nor manage."
  default     = ""

  validation {
    condition     = var.cloud_sql_instance_name == "" || can(regex("^[a-z][a-z0-9-]{0,95}[a-z0-9]$", var.cloud_sql_instance_name))
    error_message = "cloud_sql_instance_name must be empty or a valid Cloud SQL instance name."
  }
}

variable "cloud_sql_disk_gb" {
  type        = number
  description = "Initial Cloud SQL SSD size in GB."
  default     = 50

  validation {
    condition     = var.cloud_sql_disk_gb >= 20
    error_message = "cloud_sql_disk_gb must be at least 20 GB."
  }
}

variable "cloud_sql_backup_start_time" {
  type        = string
  description = "Daily UTC backup window in HH:MM format."
  default     = "18:00"

  validation {
    condition     = can(regex("^(?:[01][0-9]|2[0-3]):[0-5][0-9]$", var.cloud_sql_backup_start_time))
    error_message = "cloud_sql_backup_start_time must be HH:MM in UTC."
  }
}

variable "cloud_sql_retained_backups" {
  type        = number
  description = "Number of retained automated backups."
  default     = 30

  validation {
    condition     = var.cloud_sql_retained_backups >= 7 && var.cloud_sql_retained_backups <= 365
    error_message = "cloud_sql_retained_backups must be between 7 and 365."
  }
}

variable "cloud_sql_transaction_log_retention_days" {
  type        = number
  description = "PITR transaction log retention in days."
  default     = 7

  validation {
    condition     = var.cloud_sql_transaction_log_retention_days >= 7 && var.cloud_sql_transaction_log_retention_days <= 35
    error_message = "cloud_sql_transaction_log_retention_days must be between 7 and 35."
  }
}

variable "cloud_sql_maintenance_day" {
  type        = number
  description = "Cloud SQL maintenance day, 1 Monday through 7 Sunday."
  default     = 7

  validation {
    condition     = var.cloud_sql_maintenance_day >= 1 && var.cloud_sql_maintenance_day <= 7
    error_message = "cloud_sql_maintenance_day must be between 1 and 7."
  }
}

variable "cloud_sql_maintenance_hour" {
  type        = number
  description = "Cloud SQL maintenance hour in UTC."
  default     = 19

  validation {
    condition     = var.cloud_sql_maintenance_hour >= 0 && var.cloud_sql_maintenance_hour <= 23
    error_message = "cloud_sql_maintenance_hour must be between 0 and 23."
  }
}

variable "artifact_registry_repository" {
  type        = string
  description = "Artifact Registry repository name."
  default     = "oday-plus-dev"
}

variable "artifact_retention_days" {
  type        = number
  description = "Minimum artifact bucket object retention in days."
  default     = 365

  validation {
    condition     = var.artifact_retention_days >= 30
    error_message = "artifact_retention_days must be at least 30."
  }
}

variable "snapshot_retention_days" {
  type        = number
  description = "Minimum source snapshot retention in days."
  default     = 365

  validation {
    condition     = var.snapshot_retention_days >= 30
    error_message = "snapshot_retention_days must be at least 30."
  }
}

variable "audit_retention_period_seconds" {
  type        = number
  description = "WORM retention period for audit evidence objects."
  default     = 220924800 # 2557 days, approximately seven years.

  validation {
    condition     = var.audit_retention_period_seconds >= 31536000
    error_message = "audit_retention_period_seconds must be at least one year."
  }
}

variable "service_auth_issuer" {
  type        = string
  description = "Issuer that mints Cloud Run service-identity and deployment smoke tokens. Required in every auth mode; ODP_AUTH_ISSUER is its migration alias."
  default     = "https://accounts.google.com"
}

variable "service_auth_jwks_uri" {
  type        = string
  description = "JWKS endpoint for the service-identity issuer. Required in every auth mode; ODP_AUTH_JWKS_URI is its migration alias."
  default     = "https://www.googleapis.com/oauth2/v3/certs"
}

variable "service_auth_audiences" {
  type        = set(string)
  description = "Audiences the API accepts for service-identity and deployment smoke tokens. Falls back to oidc_audiences when empty so pre-contract deployments keep their existing audience list."
  default     = []
}

variable "oidc_issuer" {
  type        = string
  description = "Trusted OIDC issuer URL. Only consumed when auth_mode is \"oidc\"."
  default     = ""
}

variable "oidc_audiences" {
  type        = set(string)
  description = "Accepted OIDC API audiences. Only added to the accepted audience set when auth_mode is \"oidc\"."
  default     = []
}

variable "oidc_jwks_uri" {
  type        = string
  description = "Trusted OIDC JWKS endpoint. Only consumed when auth_mode is \"oidc\"."
  default     = ""
}

variable "oidc_jwks_cache_ttl_seconds" {
  type        = number
  description = "Bounded JWKS cache lifetime."
  default     = 300

  validation {
    condition     = var.oidc_jwks_cache_ttl_seconds >= 30 && var.oidc_jwks_cache_ttl_seconds <= 3600
    error_message = "oidc_jwks_cache_ttl_seconds must be between 30 and 3600."
  }
}

variable "oidc_leeway_seconds" {
  type        = number
  description = "Maximum JWT clock-skew leeway."
  default     = 60

  validation {
    condition     = var.oidc_leeway_seconds >= 0 && var.oidc_leeway_seconds <= 300
    error_message = "oidc_leeway_seconds must be between 0 and 300."
  }
}

variable "mlflow_tracking_uri" {
  type        = string
  description = "Remote MLflow tracking/registry URI."
  default     = ""
}


variable "model_runtime_config" {
  type        = map(string)
  description = "Non-secret production model and OSS engine metadata passed as environment variables."
  default     = {}
}

variable "model_secret_refs" {
  type = map(object({
    secret_id = string
    version   = string
  }))
  description = "Model registry credential environment variable to pinned Secret Manager secret id/version."
  default     = {}
}

variable "runtime_additional_env" {
  type        = map(string)
  description = "Additional non-secret runtime environment. Reserved production controls cannot be overridden."
  default     = {}
}

variable "runtime_additional_secret_refs" {
  type = map(object({
    secret_id = string
    version   = string
  }))
  description = "Additional runtime secret environment variable to pinned Secret Manager secret id/version."
  default     = {}
}

variable "api_invoker_members" {
  type        = set(string)
  description = "IAM members allowed to invoke the API. Production requires an explicit non-public set."
  default     = []
}

variable "api_min_instances" {
  type        = number
  description = "Cloud Run minimum instances."
  default     = 0

  validation {
    condition     = var.api_min_instances >= 0
    error_message = "api_min_instances cannot be negative."
  }
}

variable "api_max_instances" {
  type        = number
  description = "Cloud Run maximum instances."
  default     = 10

  validation {
    condition     = var.api_max_instances >= 1
    error_message = "api_max_instances must be at least one."
  }
}

variable "api_cpu" {
  type        = string
  description = "Cloud Run API CPU limit."
  default     = "2"
}

variable "api_memory" {
  type        = string
  description = "Cloud Run API memory limit."
  default     = "2Gi"
}

variable "pubsub_ack_deadline_seconds" {
  type        = number
  description = "Worker acknowledgement deadline."
  default     = 60

  validation {
    condition     = var.pubsub_ack_deadline_seconds >= 10 && var.pubsub_ack_deadline_seconds <= 600
    error_message = "pubsub_ack_deadline_seconds must be between 10 and 600."
  }
}

variable "pubsub_message_retention_seconds" {
  type        = number
  description = "Source and dead-letter subscription message retention."
  default     = 604800

  validation {
    condition     = var.pubsub_message_retention_seconds >= 86400 && var.pubsub_message_retention_seconds <= 2678400
    error_message = "pubsub_message_retention_seconds must be between one and 31 days."
  }
}

variable "pubsub_max_delivery_attempts" {
  type        = number
  description = "Delivery attempts before routing to DLQ."
  default     = 5

  validation {
    condition     = var.pubsub_max_delivery_attempts >= 5 && var.pubsub_max_delivery_attempts <= 100
    error_message = "pubsub_max_delivery_attempts must be between 5 and 100."
  }
}

variable "monitoring_notification_emails" {
  type        = set(string)
  description = "Email addresses that receive Cloud Monitoring alerts; one email notification channel is created per address. Never commit personal addresses; supply them through the environment's tfvars. Production requires this or monitoring_notification_channel_ids."
  default     = []

  validation {
    condition = alltrue([
      for email in var.monitoring_notification_emails :
      can(regex("^[^@[:space:]]+@[^@[:space:]]+\\.[^@[:space:]]+$", email))
    ])
    error_message = "monitoring_notification_emails must contain only email addresses."
  }
}

variable "monitoring_notification_channel_ids" {
  type        = set(string)
  description = "Existing Cloud Monitoring notification channel resource names (projects/<project>/notificationChannels/<id>), for example a paging integration owned outside Terraform."
  default     = []

  validation {
    condition = alltrue([
      for channel in var.monitoring_notification_channel_ids :
      can(regex("^projects/[^/]+/notificationChannels/[0-9]+$", channel))
    ])
    error_message = "monitoring_notification_channel_ids must be projects/<project>/notificationChannels/<numeric id> resource names."
  }
}

variable "monitoring_api_uptime_host" {
  type        = string
  description = "Host that external uptime checkers can reach for the API /platform/health check, authenticated with the Monitoring service agent OIDC token. Empty skips the API uptime check; production requires it. The Terraform API ingress is internal-load-balancer only, so the run.app host is not reachable unless ingress or a load balancer provides a path."
  default     = ""

  validation {
    condition     = var.monitoring_api_uptime_host == "" || can(regex("^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$", var.monitoring_api_uptime_host))
    error_message = "monitoring_api_uptime_host must be empty or a bare lowercase host name without scheme, port, or path."
  }
}

variable "monitoring_cloud_sql_max_connections" {
  type        = number
  description = "Effective PostgreSQL max_connections of the Cloud SQL instance; the connection saturation alert fires above 80% of it. Null skips that condition; production requires it."
  default     = null

  validation {
    condition     = var.monitoring_cloud_sql_max_connections == null || try(var.monitoring_cloud_sql_max_connections >= 10, false)
    error_message = "monitoring_cloud_sql_max_connections must be null or at least 10."
  }
}
