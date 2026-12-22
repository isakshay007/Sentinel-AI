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
