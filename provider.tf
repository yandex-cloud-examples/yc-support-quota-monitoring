terraform {
  required_version = ">= 1.5.0, < 2.0.0"

  required_providers {
    yandex = {
      source  = "yandex-cloud/yandex"
      version = "~> 0.261.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.8"
    }
  }
}

provider "yandex" {
  # Authenticate through YC_TOKEN or YC_SERVICE_ACCOUNT_KEY_FILE.
  folder_id = var.monitoring_folder_id
  zone      = "ru-central1-a"
}
