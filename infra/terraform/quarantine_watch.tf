# quarantine_watch — per-device anomaly quarantine watchdog (ALERT-ONLY).
#
# Reads cloud telemetry only (Cosmos `detections` + Redis `audio_bursts`) and
# flags a device on FP spike / impossible cadence / GPS jump. Deployed ALERT-ONLY
# (no --enforce): it logs anomalies to Log Analytics and takes NO action. A real
# alert-delivery mechanism is a later add; flipping to enforce (auto-suspend the
# token) is a one-env change (QUARANTINE_ENFORCE=1) AFTER thresholds are tuned
# against real fleet baselines — auto-revoking the shared ARGOS-SHAW-* gateway on
# a false positive would drop every Shaw station, so enforce stays off here.
#
# Passwordless: Cosmos via the shared managed identity (already Cosmos Data
# Contributor — read queries need no new role), Redis via the redis-url secret.
# So alert-only needs NO additional role assignment. Tiny (0.25 vCPU), one
# replica looping on QUARANTINE_INTERVAL. Count-gated off by default like the
# feeders, so a full apply won't surprise-create it.

locals {
  quarantine_watch_image = var.quarantine_watch_image != "" ? var.quarantine_watch_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "quarantine_watch" {
  count                        = var.quarantine_watch_enabled ? 1 : 0
  name                         = "drone-audio-quarantine-watch"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.ingest.id]
  }
  # ACR pull: identity when AcrPull granted, admin-cred fallback otherwise.
  dynamic "registry" {
    for_each = var.grant_acr_pull ? [1] : []
    content {
      server   = azurerm_container_registry.acr.login_server
      identity = azurerm_user_assigned_identity.ingest.id
    }
  }
  dynamic "registry" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      server               = azurerm_container_registry.acr.login_server
      username             = azurerm_container_registry.acr.admin_username
      password_secret_name = "acr-password"
    }
  }

  secret {
    name  = "redis-url"
    value = local.redis_url
  }
  dynamic "secret" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      name  = "acr-password"
      value = azurerm_container_registry.acr.admin_password
    }
  }

  template {
    # One watchdog; it sleeps between passes (no need to scale).
    min_replicas = 1
    max_replicas = 1

    container {
      name   = "quarantine-watch"
      image  = local.quarantine_watch_image
      cpu    = 0.25
      memory = "0.5Gi"

      env {
        name        = "QUARANTINE_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "QUARANTINE_COSMOS_ENDPOINT"
        value = azurerm_cosmosdb_account.detections.endpoint
      }
      env {
        name  = "QUARANTINE_COSMOS_DATABASE"
        value = azurerm_cosmosdb_sql_database.main.name
      }
      env {
        name  = "QUARANTINE_INTERVAL"
        value = tostring(var.quarantine_watch_interval_seconds)
      }
      env {
        name  = "QUARANTINE_WINDOW_MIN"
        value = tostring(var.quarantine_watch_window_min)
      }
      env {
        name  = "QUARANTINE_FP_MAX"
        value = tostring(var.quarantine_watch_fp_max)
      }
      env {
        name  = "QUARANTINE_MAX_KMH"
        value = tostring(var.quarantine_watch_max_kmh)
      }
      # ALERT-ONLY: QUARANTINE_ENFORCE intentionally unset (defaults off).
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.ingest.client_id
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].container[0].env]
  }
}

variable "quarantine_watch_enabled" {
  description = "Create the quarantine watchdog Container App (alert-only). Off by default; enable with a targeted apply."
  type        = bool
  default     = false
}

variable "quarantine_watch_image" {
  type    = string
  default = ""
}

variable "quarantine_watch_interval_seconds" {
  description = "Scan cadence. 300 = every 5 min."
  type        = number
  default     = 300
}

variable "quarantine_watch_window_min" {
  description = "Lookback window per scan (minutes)."
  type        = number
  default     = 60
}

variable "quarantine_watch_fp_max" {
  description = "Max confirmed detections/window before an FP-spike flag."
  type        = number
  default     = 12
}

variable "quarantine_watch_max_kmh" {
  description = "Max plausible sensor speed before a GPS-jump flag."
  type        = number
  default     = 200
}

output "quarantine_watch_app" {
  value = var.quarantine_watch_enabled ? azurerm_container_app.quarantine_watch[0].name : ""
}
