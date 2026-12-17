# Emails the given recipients when a benchmark run on a cloud VM ends in ER or
# OOM, so a broken campaign can be stopped early.
#
# The runner prints a line starting with BENCHMARK_ALERT for each such run (see
# runner/utils/alerts.py), and the VMs send their output to Cloud Logging. This
# log-based alert policy watches for that line.
#
# Unlike ../main.tf, which is applied per campaign, this is applied once per
# project; see ../README.md.

terraform {
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 4.0"
    }
  }
}

provider "google" {
  project = var.project_id
}

variable "project_id" {
  description = "GCP Project ID"
  type        = string
}

variable "notification_emails" {
  description = "Email addresses for benchmark and campaign notifications"
  type        = list(string)

  validation {
    condition     = length(var.notification_emails) > 0
    error_message = "Give at least one email address."
  }
}

resource "google_monitoring_notification_channel" "email" {
  for_each = toset(var.notification_emails)

  display_name = "Solver benchmark alerts: ${each.value}"
  type         = "email"
  labels = {
    email_address = each.value
  }
}

resource "google_monitoring_alert_policy" "benchmark_failures" {
  display_name = "Solver benchmark: run ended in ER or OOM"
  combiner     = "OR"

  conditions {
    display_name = "The runner reported ER or OOM"
    condition_matched_log {
      # Audit logs of changes to this policy contain the filter text itself,
      # so leave them out, or every change would send an alert
      filter = "\"BENCHMARK_ALERT\" AND NOT logName:\"cloudaudit.googleapis.com\""
    }
  }

  alert_strategy {
    # At most one email per 5 minutes, however many runs fail
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "1800s"
  }

  notification_channels = [
    for channel in google_monitoring_notification_channel.email : channel.name
  ]

  documentation {
    mime_type = "text/markdown"
    content   = <<-EOT
      A benchmark run ended in ER (error) or OOM (out of memory). The log
      entry names the problem, solver configuration, year, run ID and VM
      (host). Check that VM's logs, and stop the campaign if the failure
      points to a bug or a misconfigured run.
    EOT
  }
}

# The scheduled, read-only campaign monitor emits structured log notices.
resource "google_monitoring_alert_policy" "campaign_notices" {
  for_each = {
    slots    = "VM slots available"
    critical = "Review required before further launches"
    complete = "Campaign complete"
    quality  = "Numerical quality warning"
  }

  display_name = "Solver benchmark: ${each.value}"
  combiner     = "OR"

  conditions {
    display_name = each.value
    condition_matched_log {
      filter = "resource.type=\"cloud_run_job\" AND jsonPayload.event=\"BENCHMARK_CAMPAIGN_NOTICE\" AND jsonPayload.kind=\"${each.key}\""
      label_extractors = {
        campaign = "EXTRACT(jsonPayload.campaign)"
        message  = "EXTRACT(jsonPayload.message)"
      }
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "600s"
    }
    auto_close = "1800s"
  }

  notification_channels = [
    for channel in google_monitoring_notification_channel.email : channel.name
  ]

  documentation {
    mime_type = "text/markdown"
    content   = <<-EOT
      Campaign: $${log.extracted_label.campaign}

      $${log.extracted_label.message}

      Open the matching monitor log for the full state and proposed command.
      Recheck slots before applying a campaign. The monitor never creates or stops VMs.
    EOT
  }
}
