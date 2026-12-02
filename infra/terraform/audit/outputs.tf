output "bucket_name" {
  value       = google_storage_bucket.worm.name
  description = "Versioned retention-policy bucket used as the WORM-capable audit evidence sink."
}

output "worm_sink_uri" {
  value       = "gs://${google_storage_bucket.worm.name}/audit-evidence"
  description = "Runtime ODP_AUDIT_WORM_SINK_URI for immutable audit evidence writes."
}

output "writer_service_account" {
  value       = google_service_account.writer.email
  description = "Append-only writer service account; it has objectCreator and no delete/update grant."
}

output "retention_manager_service_account" {
  value       = google_service_account.retention_manager.email
  description = "Separated service account for governed retention operations."
}

output "recovery_reader_service_account" {
  value       = google_service_account.recovery_reader.email
  description = "Separated recovery identity with only storage.objects.get on the audit bucket."
}

output "recovery_object_get_role" {
  value       = google_project_iam_custom_role.recovery_get.name
  description = "Existing get-only role for prefix-scoped audit recovery."
}
