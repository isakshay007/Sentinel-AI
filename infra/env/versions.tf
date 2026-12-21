terraform {
  required_version = ">= 1.6"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 6.0, < 8.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  backend "gcs" {
    prefix = "env"
  }
}

# Project owner's credentials (GOOGLE_OAUTH_ACCESS_TOKEN, set by up.sh / down.sh).
provider "google" {
  project = var.project_id
  region  = var.region
}
