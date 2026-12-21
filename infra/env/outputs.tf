output "registry" {
  description = "Docker repository prefix for image tags."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

output "cluster" {
  value = var.cluster ? google_container_cluster.sentinel[0].name : null
}
