output "state_bucket" {
  value = google_storage_bucket.tfstate.name
}

output "budget" {
  value = google_billing_budget.credit.name
}

output "budget_topic" {
  value = google_pubsub_topic.budget.id
}

output "guard_function" {
  value = google_cloudfunctions2_function.guard.name
}
