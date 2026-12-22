output "registry" {
  description = "Docker repository prefix for image tags."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

output "cluster" {
  value = var.cluster ? google_container_cluster.sentinel[0].name : null
}

output "agents_service_account" {
  description = "Google service account of Sentinel's backend pod (Helm value gcp.serviceAccount)."
  value       = google_service_account.agents.email
}

output "ci_workload_identity_provider" {
  description = "For google-github-actions/auth (workload_identity_provider) in .github/workflows/ci.yml."
  value       = google_iam_workload_identity_pool_provider.github.name
}

output "ci_service_account" {
  value = google_service_account.ci_images.email
}

output "console_ip" {
  description = "The console's address for this window; its hostname is <ip with dashes>.nip.io."
  value       = var.cluster ? google_compute_global_address.console[0].address : null
}
