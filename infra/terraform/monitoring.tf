# Cloud Monitoring for the Terraform-managed runtime (ODP-PROD-MONITORING-ALERTING-001).
#
# Thresholds live in one place below; each cites the repository source that
# owns it. Notification targets are never hard-coded: they come from
# monitoring_notification_emails / monitoring_notification_channel_ids, and the
# production contract in checks.tf fails closed when prod has neither.

locals {
  # Ratified API p95 budget: docs/design/ODP-PGAP-RELIABILITY-001_SLO_AND_DR_TARGETS_RATIFICATION.md §2
  # (<= 3.0 s), measured on run.googleapis.com/request_latencies per obligation
  # ODP-NFR-PERF-001-PROD. infra/monitoring/slo.json (800 ms) is unratified and
  # the < 5 s watch-window value is a manual rollback aid, so neither is used.
  monitoring_api_latency_p95_threshold_ms = 3000

  # Watch-window error-rate SLO "< 5%": docs/evidence/runtime/ODP-PROD-OPS-WATCH-PARAMS-001/README.md §2.
  monitoring_5xx_ratio_threshold = 0.05

  # Rollback trigger windows ("持續 5 分鐘", "連續失敗 3 次"): same README §2.
  monitoring_sustained_window = "300s"
  monitoring_uptime_period    = "60s"
  monitoring_uptime_duration  = "180s"

  # Engineering defaults with no ratified source; tune after first production
  # traffic. Connection saturation is relative to the human-supplied
  # monitoring_cloud_sql_max_connections because the tier-derived default is
  # not pinned by a database flag.
  monitoring_cloud_sql_cpu_threshold        = 0.8
  monitoring_cloud_sql_disk_threshold       = 0.85
  monitoring_cloud_sql_connection_threshold = 0.8
  monitoring_cloud_sql_window               = "600s"

  monitoring_notification_channels = concat(
    [for channel in google_monitoring_notification_channel.email : channel.name],
    tolist(var.monitoring_notification_channel_ids),
  )

  # Without a governed Web host the check falls back to the run.app host of a
  # Terraform-owned Web service; with neither, web_login refuses to plan.
  monitoring_web_uptime_host = (
    local.web_public_host != ""
    ? local.web_public_host
    : try(trimprefix(google_cloud_run_v2_service.web[0].uri, "https://"), "")
  )

  # By name, not by resource: the alert filters must also cover services the
  # Runtime Release deploy path owns (var.cloud_run_services_managed = false).
  monitoring_cloud_run_services = {
    api = local.api_service_name
    web = local.web_service_name
  }

  monitoring_cloud_sql_database_id = "${var.project_id}:${module.runtime_foundation.cloud_sql_instance_name}"

  # API ingress is internal-and-cloud-load-balancing and requires IAM OIDC auth.
  # External Cloud Monitoring uptime checks targeting cloud_run_revision hit
  # the direct run.app ingress and get rejected (404), whereas Cloud Scheduler
  # supports OIDC tokens directly against the public HTTPS load balancer URL
  # (https://<monitoring_api_uptime_host>/platform/health). Gated on
  # cloud_run_api_service_deployed when cloud_run_services_managed = false.
  monitoring_api_uptime_enabled = (
    var.monitoring_api_uptime_host != ""
    && (local.cloud_run_managed || var.cloud_run_api_service_deployed)
  )

  monitoring_uptime_checks = {
    web = {
      check_id      = google_monitoring_uptime_check_config.web_login.uptime_check_id
      resource_type = "uptime_url"
      group_by      = "resource.label.host"
    }
  }

  # The probe's invoker binding is service-scoped (see api_uptime_invoker).
  monitoring_api_uptime_invoker_bound = var.monitoring_api_uptime_host != "" && local.cloud_run_managed

  monitoring_runbook = "Runbook: docs/runbooks/observability-and-runbook.md; incident levels: docs/runbooks/incident-management.md."
}

resource "google_monitoring_notification_channel" "email" {
  for_each = var.monitoring_notification_emails

  display_name = "ODay Plus ${var.environment} alert email ${each.key}"
  type         = "email"
  labels = {
    email_address = each.value
  }
  user_labels = local.labels

  depends_on = [google_project_service.required]
}

resource "google_monitoring_uptime_check_config" "web_login" {
  display_name = "${local.name_prefix} web /login"
  period       = local.monitoring_uptime_period
  timeout      = "10s"

  http_check {
    path           = "/login"
    port           = 443
    use_ssl        = true
    validate_ssl   = true
    request_method = "GET"

    accepted_response_status_codes {
      status_class = "STATUS_CLASS_2XX"
    }
  }

  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = var.project_id
      host       = local.monitoring_web_uptime_host
    }
  }

  user_labels = local.labels

  lifecycle {
    precondition {
      condition     = local.monitoring_web_uptime_host != ""
      error_message = "The Web uptime check needs web_base_url when this stack does not own the Web Cloud Run service (cloud_run_services_managed = false)."
    }
  }

  depends_on = [google_project_service.required]
}

resource "google_cloud_scheduler_job" "api_health_probe" {
  # API ingress is internal-and-cloud-load-balancing, so probes must enter
  # through https://<monitoring_api_uptime_host>/platform/health with an OIDC
  # token for smoke_operator (which holds roles/run.invoker). Gated on
  # cloud_run_api_service_deployed when cloud_run_services_managed = false.
  count = local.monitoring_api_uptime_enabled ? 1 : 0

  name             = "${local.name_prefix}-api-health-probe"
  description      = "Authenticated /platform/health probe through the API HTTPS load balancer (ingress=internal-and-cloud-load-balancing)."
  region           = var.region
  schedule         = "* * * * *"
  time_zone        = "UTC"
  attempt_deadline = "15s"

  http_target {
    http_method = "GET"
    uri         = "https://${var.monitoring_api_uptime_host}/platform/health"

    oidc_token {
      service_account_email = google_service_account.smoke_operator.email
      audience              = "https://${var.monitoring_api_uptime_host}"
    }
  }

  depends_on = [
    google_project_service.required,
    google_cloud_run_v2_service.api,
  ]
}

resource "google_logging_metric" "api_health_probe_failure" {
  count = local.monitoring_api_uptime_enabled ? 1 : 0

  name        = "${local.name_prefix}_api_health_probe_failure"
  description = "Counts failed API /platform/health Cloud Scheduler OIDC probe attempts."
  filter      = <<-EOT
    resource.type="cloud_scheduler_job"
    resource.labels.job_id="${google_cloud_scheduler_job.api_health_probe[0].name}"
    resource.labels.location="${var.region}"
    jsonPayload."@type"="type.googleapis.com/google.cloud.scheduler.logging.AttemptFinished"
    severity>=ERROR
  EOT

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }

  depends_on = [
    google_project_service.required,
    google_cloud_scheduler_job.api_health_probe,
  ]
}

resource "google_monitoring_alert_policy" "api_health_probe_failure" {
  count = local.monitoring_api_uptime_enabled ? 1 : 0

  display_name          = "${local.name_prefix} api health probe failing"
  combiner              = "OR"
  severity              = "CRITICAL"
  notification_channels = local.monitoring_notification_channels
  user_labels           = merge(local.labels, { odp_alert_id = "api-availability-drop" })

  conditions {
    display_name = "api /platform/health OIDC probe failed 3 times in ${local.monitoring_uptime_duration}"

    condition_threshold {
      filter          = "resource.type = \"cloud_scheduler_job\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.api_health_probe_failure[0].name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 2
      duration        = "0s"

      aggregations {
        alignment_period     = local.monitoring_uptime_duration
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
        group_by_fields      = ["resource.label.job_id"]
      }

      trigger {
        count = 1
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "ODay Plus ${var.environment} API /platform/health OIDC probe is failing (rollback trigger: health check fails 3 times in a row). ${local.monitoring_runbook}"
  }

  depends_on = [google_logging_metric.api_health_probe_failure]
}

# Service-scoped, so it exists only with a Terraform-owned API (see
# cloud_run.tf). Where the deploy path owns the API, deploy_cloud_run_waji.sh
# grants roles/run.invoker to the smoke operator on that service.
resource "google_cloud_run_v2_service_iam_member" "api_uptime_invoker" {
  count = local.monitoring_api_uptime_invoker_bound ? 1 : 0

  project  = var.project_id
  location = google_cloud_run_v2_service.api[0].location
  name     = google_cloud_run_v2_service.api[0].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.smoke_operator.email}"
}

resource "google_monitoring_alert_policy" "uptime_failure" {
  for_each = local.monitoring_uptime_checks

  display_name          = "${local.name_prefix} ${each.key} uptime check failing"
  combiner              = "OR"
  severity              = "CRITICAL"
  notification_channels = local.monitoring_notification_channels
  user_labels           = merge(local.labels, { odp_alert_id = "api-availability-drop" })

  conditions {
    display_name = "${each.key} uptime check failed from more than one region"

    condition_threshold {
      filter          = "resource.type = \"${each.value.resource_type}\" AND metric.type = \"monitoring.googleapis.com/uptime_check/check_passed\" AND metric.labels.check_id = \"${each.value.check_id}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 1
      duration        = local.monitoring_uptime_duration

      aggregations {
        alignment_period     = local.monitoring_uptime_period
        per_series_aligner   = "ALIGN_NEXT_OLDER"
        cross_series_reducer = "REDUCE_COUNT_FALSE"
        group_by_fields      = [each.value.group_by]
      }

      trigger {
        count = 1
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "ODay Plus ${var.environment} ${each.key} uptime check is failing (rollback trigger: health check fails 3 times in a row). ${local.monitoring_runbook}"
  }
}

resource "google_monitoring_alert_policy" "cloud_run_5xx_ratio" {
  for_each = local.monitoring_cloud_run_services

  display_name          = "${local.name_prefix} ${each.key} 5xx ratio above ${format("%.0f", local.monitoring_5xx_ratio_threshold * 100)}%"
  combiner              = "OR"
  severity              = "CRITICAL"
  notification_channels = local.monitoring_notification_channels
  user_labels           = merge(local.labels, { odp_alert_id = "api-availability-drop" })

  conditions {
    display_name = "${each.value} 5xx / all requests"

    condition_threshold {
      filter             = "resource.type = \"cloud_run_revision\" AND resource.labels.service_name = \"${each.value}\" AND metric.type = \"run.googleapis.com/request_count\" AND metric.labels.response_code_class = \"5xx\""
      denominator_filter = "resource.type = \"cloud_run_revision\" AND resource.labels.service_name = \"${each.value}\" AND metric.type = \"run.googleapis.com/request_count\""
      comparison         = "COMPARISON_GT"
      threshold_value    = local.monitoring_5xx_ratio_threshold
      duration           = local.monitoring_sustained_window

      aggregations {
        alignment_period     = local.monitoring_sustained_window
        per_series_aligner   = "ALIGN_RATE"
        cross_series_reducer = "REDUCE_SUM"
        group_by_fields      = ["resource.label.service_name"]
      }

      denominator_aggregations {
        alignment_period     = local.monitoring_sustained_window
        per_series_aligner   = "ALIGN_RATE"
        cross_series_reducer = "REDUCE_SUM"
        group_by_fields      = ["resource.label.service_name"]
      }

      trigger {
        count = 1
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "ODay Plus ${var.environment} ${each.key} 5xx ratio is above the watch-window error SLO. ${local.monitoring_runbook}"
  }
}

resource "google_monitoring_alert_policy" "api_latency_p95" {
  display_name          = "${local.name_prefix} api request latency p95 above ${local.monitoring_api_latency_p95_threshold_ms} ms"
  combiner              = "OR"
  severity              = "ERROR"
  notification_channels = local.monitoring_notification_channels
  user_labels           = merge(local.labels, { odp_alert_id = "api-availability-drop" })

  conditions {
    display_name = "${local.api_service_name} request_latencies p95"

    condition_threshold {
      filter          = "resource.type = \"cloud_run_revision\" AND resource.labels.service_name = \"${local.api_service_name}\" AND metric.type = \"run.googleapis.com/request_latencies\""
      comparison      = "COMPARISON_GT"
      threshold_value = local.monitoring_api_latency_p95_threshold_ms
      duration        = local.monitoring_sustained_window

      aggregations {
        alignment_period     = local.monitoring_sustained_window
        per_series_aligner   = "ALIGN_DELTA"
        cross_series_reducer = "REDUCE_PERCENTILE_95"
        group_by_fields      = ["resource.label.service_name"]
      }

      trigger {
        count = 1
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "ODay Plus ${var.environment} API p95 latency exceeds the ratified 3.0 s budget (ODP-PGAP-RELIABILITY-001). ${local.monitoring_runbook}"
  }
}

resource "google_monitoring_alert_policy" "cloud_run_job_failed" {
  # Migration, worker, and scheduler jobs are deployed per release as
  # <base>-r-<sha12> by deploy_cloud_run_waji.sh, so the policy matches every
  # Cloud Run job in the environment project instead of fixed job names.
  display_name          = "${local.name_prefix} Cloud Run job execution failed"
  combiner              = "OR"
  severity              = "ERROR"
  notification_channels = local.monitoring_notification_channels
  user_labels           = local.labels

  conditions {
    display_name = "failed Cloud Run job executions"

    condition_threshold {
      filter          = "resource.type = \"cloud_run_job\" AND metric.type = \"run.googleapis.com/job/completed_execution_count\" AND metric.labels.result = \"failed\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"

      aggregations {
        alignment_period     = local.monitoring_sustained_window
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
        group_by_fields      = ["resource.label.job_name"]
      }

      trigger {
        count = 1
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "ODay Plus ${var.environment} Cloud Run job execution failed (rollback trigger: job failure). ${local.monitoring_runbook}"
  }
}

resource "google_monitoring_alert_policy" "cloud_sql_saturation" {
  display_name          = "${local.name_prefix} Cloud SQL saturation"
  combiner              = "OR"
  severity              = "WARNING"
  notification_channels = local.monitoring_notification_channels
  user_labels           = local.labels

  conditions {
    display_name = "Cloud SQL CPU utilization above ${format("%.0f", local.monitoring_cloud_sql_cpu_threshold * 100)}%"

    condition_threshold {
      filter          = "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${local.monitoring_cloud_sql_database_id}\" AND metric.type = \"cloudsql.googleapis.com/database/cpu/utilization\""
      comparison      = "COMPARISON_GT"
      threshold_value = local.monitoring_cloud_sql_cpu_threshold
      duration        = local.monitoring_cloud_sql_window

      aggregations {
        alignment_period   = local.monitoring_sustained_window
        per_series_aligner = "ALIGN_MEAN"
      }

      trigger {
        count = 1
      }
    }
  }

  conditions {
    display_name = "Cloud SQL disk utilization above ${format("%.0f", local.monitoring_cloud_sql_disk_threshold * 100)}%"

    condition_threshold {
      filter          = "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${local.monitoring_cloud_sql_database_id}\" AND metric.type = \"cloudsql.googleapis.com/database/disk/utilization\""
      comparison      = "COMPARISON_GT"
      threshold_value = local.monitoring_cloud_sql_disk_threshold
      duration        = local.monitoring_cloud_sql_window

      aggregations {
        alignment_period   = local.monitoring_sustained_window
        per_series_aligner = "ALIGN_MEAN"
      }

      trigger {
        count = 1
      }
    }
  }

  dynamic "conditions" {
    for_each = var.monitoring_cloud_sql_max_connections != null ? [var.monitoring_cloud_sql_max_connections] : []
    content {
      display_name = "Cloud SQL backends above ${format("%.0f", local.monitoring_cloud_sql_connection_threshold * 100)}% of max_connections"

      condition_threshold {
        filter          = "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${local.monitoring_cloud_sql_database_id}\" AND metric.type = \"cloudsql.googleapis.com/database/postgresql/num_backends\""
        comparison      = "COMPARISON_GT"
        threshold_value = floor(conditions.value * local.monitoring_cloud_sql_connection_threshold)
        duration        = local.monitoring_sustained_window

        aggregations {
          alignment_period     = local.monitoring_sustained_window
          per_series_aligner   = "ALIGN_MEAN"
          cross_series_reducer = "REDUCE_SUM"
          group_by_fields      = ["resource.label.database_id"]
        }

        trigger {
          count = 1
        }
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "ODay Plus ${var.environment} Cloud SQL ${module.runtime_foundation.cloud_sql_instance_name} is saturating CPU, disk, or connections. ${local.monitoring_runbook}"
  }
}
