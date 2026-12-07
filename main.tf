locals {
  monium_project  = "folder__${var.monitoring_folder_id}"
  monium_selector = "{project=\"${local.monium_project}\", cluster=\"${var.monium_cluster}\", service=\"${var.monium_service}\", name=\"quota.*\"}"
}

# Cloud Functions installs requirements.txt when building the function version.
data "archive_file" "quota_monitor" {
  type        = "zip"
  output_path = "${path.module}/quota-monitor.zip"

  source {
    filename = "index.py"
    content  = file("${path.module}/index.py")
  }

  source {
    filename = "requirements.txt"
    content  = file("${path.module}/requirements.txt")
  }
}

resource "yandex_iam_service_account" "quota_monitor_sa" {
  name        = "quota-monitor-sa"
  description = "service account for quota monitoring function"
  folder_id   = var.monitoring_folder_id
}

resource "yandex_resourcemanager_folder_iam_binding" "quota-monitor-sa-monitoring" {
  depends_on = [yandex_iam_service_account.quota_monitor_sa]
  folder_id  = var.monitoring_folder_id

  role = "monium.metrics.writer"

  members = [
    "serviceAccount:${yandex_iam_service_account.quota_monitor_sa.id}",
  ]
}

resource "yandex_organizationmanager_organization_iam_binding" "quota-monitor-sa-quota-manager" {
  organization_id = var.monitoring_organization_id

  role = "quota-manager.viewer"

  members = [
    "serviceAccount:${yandex_iam_service_account.quota_monitor_sa.id}",
  ]
}

locals {
  create_monium_api_key = var.monium_api_key_secret_id == null
  monium_secret_id      = local.create_monium_api_key ? yandex_lockbox_secret.monium[0].id : var.monium_api_key_secret_id
  monium_version_id     = local.create_monium_api_key ? yandex_iam_service_account_api_key.monium[0].output_to_lockbox_version_id : data.yandex_lockbox_secret.monium_api_key[0].current_version[0].id
}

resource "yandex_lockbox_secret" "monium" {
  count     = local.create_monium_api_key ? 1 : 0
  name      = "quota-monitor-monium-api-key"
  folder_id = var.monitoring_folder_id
}

resource "yandex_iam_service_account_api_key" "monium" {
  count              = local.create_monium_api_key ? 1 : 0
  service_account_id = yandex_iam_service_account.quota_monitor_sa.id
  description        = "Quota monitor metrics export to Monium"
  scopes             = ["yc.monium.metrics.write"]

  output_to_lockbox {
    secret_id            = yandex_lockbox_secret.monium[0].id
    entry_for_secret_key = var.monium_api_key_secret_entry
  }
}

data "yandex_lockbox_secret" "monium_api_key" {
  count     = local.create_monium_api_key ? 0 : 1
  secret_id = var.monium_api_key_secret_id
}

resource "yandex_lockbox_secret_iam_member" "quota_monitor_reader" {
  secret_id = local.monium_secret_id
  role      = "lockbox.payloadViewer"
  member    = "serviceAccount:${yandex_iam_service_account.quota_monitor_sa.id}"
}

resource "yandex_function" "quota_monitor_function" {
  depends_on = [
    yandex_resourcemanager_folder_iam_binding.quota-monitor-sa-monitoring,
    yandex_organizationmanager_organization_iam_binding.quota-monitor-sa-quota-manager,
    yandex_lockbox_secret_iam_member.quota_monitor_reader,
  ]
  name        = "quotamonitor"
  description = "Quota monitoring serverless function"
  entrypoint  = "index.handler"
  folder_id   = var.monitoring_folder_id
  environment = {
    FOLDER_ID      = var.monitoring_folder_id
    BILLING_ID     = var.monitoring_billing_account_id
    MONIUM_CLUSTER = var.monium_cluster
    MONIUM_SERVICE = var.monium_service
  }
  execution_timeout  = "60"
  service_account_id = yandex_iam_service_account.quota_monitor_sa.id
  runtime            = "python312"
  memory             = 128
  user_hash          = data.archive_file.quota_monitor.output_base64sha256

  secrets {
    id                   = local.monium_secret_id
    version_id           = local.monium_version_id
    key                  = var.monium_api_key_secret_entry
    environment_variable = "MONIUM_API_KEY"
  }

  content {
    zip_filename = data.archive_file.quota_monitor.output_path
  }

}

resource "yandex_function_iam_binding" "quota_monitor_function_iam" {
  depends_on  = [yandex_function.quota_monitor_function]
  function_id = yandex_function.quota_monitor_function.id
  role        = "serverless.functions.invoker"

  members = [
    "serviceAccount:${yandex_iam_service_account.quota_monitor_sa.id}",
  ]
}

resource "yandex_serverless_triggers" "quota_monitor_function_trigger" {
  depends_on = [yandex_function_iam_binding.quota_monitor_function_iam]

  name      = "quotamonitortrigger"
  folder_id = var.monitoring_folder_id

  source = {
    timer = {
      cron_expression = "*/30 * ? * * *"
    }
  }

  action = [{
    invoke_function = {
      function_id        = yandex_function.quota_monitor_function.id
      function_tag       = "$latest"
      service_account_id = yandex_iam_service_account.quota_monitor_sa.id
    }
  }]
}

resource "yandex_monitoring_dashboard" "quota_monitor_clouds" {
  name        = "quota-monitor-clouds"
  description = "Dashboard for monitoring Clouds quota usage"
  title       = "Quota monitor (Clouds)"
  folder_id   = var.monitoring_folder_id

  parametrization {
    selectors = local.monium_selector

    parameters {
      id          = "cloud_id"
      title       = "Cloud ID"
      description = "Select cloud to monitor"
      hidden      = false
      label_values {
        label_key       = "cloud_id"
        selectors       = local.monium_selector
        multiselectable = false
        default_values  = []
      }
    }

    parameters {
      id          = "service"
      title       = "Service"
      description = "Select service to monitor"
      hidden      = false
      label_values {
        label_key       = "_service"
        selectors       = local.monium_selector
        multiselectable = false
        default_values  = []
      }
    }
  }

  widgets {
    chart {
      title          = "Quotas"
      description    = "Current usage vs quota limits"
      chart_id       = "quotas_chart"
      display_legend = false
      freeze         = "FREEZE_DURATION_UNSPECIFIED"

      queries {
        downsampling {
          disabled         = true
          gap_filling      = "GAP_FILLING_UNSPECIFIED"
          grid_aggregation = "GRID_AGGREGATION_UNSPECIFIED"
        }

        target {
          query     = <<-EOT
            alias({
              project = "${local.monium_project}",
              cluster = "${var.monium_cluster}",
              name = "quota.*",
              service = "${var.monium_service}",
              _service = "{{service}}",
              cloud_id = "{{cloud_id}}",
              _quota_name = "*",
              _quota_type = "value"
            },
            "Value: {{_quota_name}}")
          EOT
          text_mode = true
          hidden    = false

        }

        target {
          query     = <<-EOT
            alias({
              project = "${local.monium_project}",
              cluster = "${var.monium_cluster}",
              name = "quota.*",
              service = "${var.monium_service}",
              _service = "{{service}}",
              cloud_id = "{{cloud_id}}",
              _quota_name = "*",
              _quota_type = "limit"
            },
            "Limit: {{_quota_name}}")
          EOT
          text_mode = true
          hidden    = false

        }
      }

      visualization_settings {
        type        = "VISUALIZATION_TYPE_LINE"
        interpolate = "INTERPOLATE_LINEAR"
        aggregation = "SERIES_AGGREGATION_AVG"
        normalize   = false
        show_labels = false

        yaxis_settings {
          left {
            type        = "YAXIS_TYPE_LINEAR"
            unit_format = "UNIT_FORMAT_UNSPECIFIED"
          }
          right {
            type        = "YAXIS_TYPE_LINEAR"
            unit_format = "UNIT_FORMAT_UNSPECIFIED"
          }
        }
      }

    }

    position {
      x = 0
      y = 0
      w = 36
      h = 15
    }
  }
}

resource "yandex_monitoring_dashboard" "quota_monitor_billing" {
  name        = "quota-monitor-billing"
  description = "Dashboard for monitoring billing accounts quota usage"
  title       = "Quota monitor (Billing)"
  folder_id   = var.monitoring_folder_id

  parametrization {
    selectors = local.monium_selector

    parameters {
      id          = "billing_account_id"
      title       = "Billing Account ID"
      description = "Select billing account to monitor"
      hidden      = false
      label_values {
        label_key       = "billing_account_id"
        selectors       = local.monium_selector
        multiselectable = false
        default_values  = []
      }
    }
  }

  widgets {
    chart {
      title          = "Quotas"
      description    = "Current usage vs quota limits for billing account"
      chart_id       = "billing_quotas_chart"
      display_legend = false
      freeze         = "FREEZE_DURATION_UNSPECIFIED"

      queries {
        downsampling {
          disabled         = true
          gap_filling      = "GAP_FILLING_UNSPECIFIED"
          grid_aggregation = "GRID_AGGREGATION_UNSPECIFIED"
        }

        target {
          query     = <<-EOT
            alias({
              project = "${local.monium_project}",
              cluster = "${var.monium_cluster}",
              name = "quota.*",
              service = "${var.monium_service}",
              billing_account_id = "{{billing_account_id}}",
              _quota_name = "*",
              _quota_type = "value"
            },
            "Value: {{_quota_name}}")
          EOT
          text_mode = true
          hidden    = false
        }

        target {
          query     = <<-EOT
            alias({
              project = "${local.monium_project}",
              cluster = "${var.monium_cluster}",
              name = "quota.*",
              service = "${var.monium_service}",
              billing_account_id = "{{billing_account_id}}",
              _quota_name = "*",
              _quota_type = "limit"
            },
            "Limit: {{_quota_name}}")
          EOT
          text_mode = true
          hidden    = false
        }
      }

      visualization_settings {
        type        = "VISUALIZATION_TYPE_LINE"
        interpolate = "INTERPOLATE_LINEAR"
        aggregation = "SERIES_AGGREGATION_AVG"
        normalize   = false
        show_labels = false

        yaxis_settings {
          left {
            type        = "YAXIS_TYPE_LINEAR"
            unit_format = "UNIT_FORMAT_UNSPECIFIED"
          }
          right {
            type        = "YAXIS_TYPE_LINEAR"
            unit_format = "UNIT_FORMAT_UNSPECIFIED"
          }
        }
      }

    }

    position {
      x = 0
      y = 0
      w = 36
      h = 15
    }
  }
}

resource "yandex_monitoring_dashboard" "quota_monitor_organization_manager" {
  name        = "quota-monitor-organization"
  description = "Dashboard for monitoring Organization Manager quota usage"
  title       = "Quota monitor (Organization Manager)"
  folder_id   = var.monitoring_folder_id

  parametrization {
    selectors = local.monium_selector

    parameters {
      id          = "organization_id"
      title       = "Organization ID"
      description = "Select organization to monitor"
      hidden      = false
      label_values {
        label_key       = "org_id"
        selectors       = local.monium_selector
        multiselectable = false
        default_values  = []
      }
    }
  }

  widgets {
    chart {
      title          = "Resource Manager"
      description    = "Resource Manager quotas for organization"
      chart_id       = "resource_manager_chart"
      display_legend = false
      freeze         = "FREEZE_DURATION_UNSPECIFIED"

      queries {
        downsampling {
          disabled         = true
          gap_filling      = "GAP_FILLING_UNSPECIFIED"
          grid_aggregation = "GRID_AGGREGATION_UNSPECIFIED"
        }

        target {
          query     = <<EOT
            alias({
              project = "${local.monium_project}",
              cluster = "${var.monium_cluster}",
              name = "quota.*",
              service = "${var.monium_service}",
              org_id = "{{organization_id}}",
              _service = "resource-manager",
              _quota_name = "*",
              _quota_type = "value"
            },
            "Value: {{_quota_name}}")
          EOT
          text_mode = true
          hidden    = false
        }

        target {
          query     = <<EOT
            alias({
              project = "${local.monium_project}",
              cluster = "${var.monium_cluster}",
              name = "quota.*",
              service = "${var.monium_service}",
              org_id = "{{organization_id}}",
              _service = "resource-manager",
              _quota_name = "*",
              _quota_type = "limit"
            },
            "Limit: {{_quota_name}}")
          EOT
          text_mode = true
          hidden    = false
        }
      }

      visualization_settings {
        type        = "VISUALIZATION_TYPE_LINE"
        interpolate = "INTERPOLATE_LINEAR"
        aggregation = "SERIES_AGGREGATION_AVG"
        normalize   = false
        show_labels = false

        yaxis_settings {
          left {
            type        = "YAXIS_TYPE_LINEAR"
            unit_format = "UNIT_FORMAT_UNSPECIFIED"
          }
          right {
            type        = "YAXIS_TYPE_LINEAR"
            unit_format = "UNIT_FORMAT_UNSPECIFIED"
          }
        }
      }

    }

    position {
      x = 0
      y = 0
      w = 36
      h = 15
    }
  }

  widgets {
    chart {
      title          = "Organization Manager"
      description    = "Organization Manager quotas"
      chart_id       = "org_manager_chart"
      display_legend = false
      freeze         = "FREEZE_DURATION_UNSPECIFIED"

      queries {
        downsampling {
          disabled         = true
          gap_filling      = "GAP_FILLING_UNSPECIFIED"
          grid_aggregation = "GRID_AGGREGATION_UNSPECIFIED"
        }

        target {
          query     = <<EOT
            alias({
              project = "${local.monium_project}",
              cluster = "${var.monium_cluster}",
              name = "quota.*",
              service = "${var.monium_service}",
              org_id = "{{organization_id}}",
              _service = "organization-manager",
              _quota_name = "*",
              _quota_type = "value"
            },
            "Value: {{_quota_name}}")
          EOT
          text_mode = true
          hidden    = false
        }

        target {
          query     = <<EOT
            alias({
              project = "${local.monium_project}",
              cluster = "${var.monium_cluster}",
              name = "quota.*",
              service = "${var.monium_service}",
              org_id = "{{organization_id}}",
              _service = "organization-manager",
              _quota_name = "*",
              _quota_type = "limit"
            },
            "Limit: {{_quota_name}}")
          EOT
          text_mode = true
          hidden    = false
        }
      }

      visualization_settings {
        type        = "VISUALIZATION_TYPE_LINE"
        interpolate = "INTERPOLATE_LINEAR"
        aggregation = "SERIES_AGGREGATION_AVG"
        normalize   = false
        show_labels = false

        yaxis_settings {
          left {
            type        = "YAXIS_TYPE_LINEAR"
            unit_format = "UNIT_FORMAT_UNSPECIFIED"
          }
          right {
            type        = "YAXIS_TYPE_LINEAR"
            unit_format = "UNIT_FORMAT_UNSPECIFIED"
          }
        }
      }

    }

    position {
      x = 0
      y = 15
      w = 36
      h = 15
    }
  }
}
