terraform {
  required_version = ">= 1.6"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 6.0, < 8.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
  }

  # State lives in the bucket this layer creates (see infra/README.md for the first-run steps).
  backend "gcs" {
    prefix = "bootstrap"
  }
}

# Project resources: the project owner's credentials (GOOGLE_OAUTH_ACCESS_TOKEN or ADC).
provider "google" {
  project = var.project_id
  region  = var.region
}

# Budget only: the billing account belongs to a different Google login, so it gets its own token.
provider "google" {
  alias                 = "billing"
  access_token          = var.billing_access_token
  billing_project       = var.project_id
  user_project_override = true
}
