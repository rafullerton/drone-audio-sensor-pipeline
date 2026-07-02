# Shaw live-data bridge — long-running Container App (no ingress).
#
# Pulls live audio from the QST API (Keycloak client-credentials) for the Shaw
# SH-series sensors and POSTs 5-second FLAC bursts to the ingest service, tagged
# origin=argos — the same data path as a real phone. The QST client secret is
# held as a Container App secret; pass it (and the other QST_* values) at apply
# from the credentials .env. Single replica: one bridge process polls the whole
# station roster, so it must not scale out.
#
# STATUS 2026-07-02: the upstream Argos/QST remote (qst.project-argos.com) is
# permanently DOWN — the bridge's pulls fail on DNS resolution. The live app was
# disabled (removed) on 2026-07-02; it stays count-gated off (empty
# qst_client_secret) until/unless the remote returns. Archived Shaw audio in the
# blob store is a separate, healthy path (written by the archiver, not this).

locals {
  shaw_bridge_image = var.shaw_bridge_image != "" ? var.shaw_bridge_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "shaw_bridge" {
  count = var.qst_client_secret != "" ? 1 : 0

  name                         = "drone-audio-shaw-bridge"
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
    name  = "qst-client-secret"
    value = var.qst_client_secret
  }
  dynamic "secret" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      name  = "acr-password"
      value = azurerm_container_registry.acr.admin_password
    }
  }

  template {
    # One bridge process covers the whole roster — never scale out.
    min_replicas = 1
    max_replicas = 1

    container {
      name   = "shaw-bridge"
      image  = local.shaw_bridge_image
      cpu    = 0.5
      memory = "1Gi"

      # QST credentials (Keycloak client-credentials).
      env {
        name  = "QST_KC_URL"
        value = var.qst_kc_url
      }
      env {
        name  = "QST_REALM"
        value = var.qst_realm
      }
      env {
        name  = "QST_CLIENT_ID"
        value = var.qst_client_id
      }
      env {
        name        = "QST_CLIENT_SECRET"
        secret_name = "qst-client-secret"
      }
      env {
        name  = "QST_API_BASE"
        value = var.qst_api_base
      }

      # Data plane: POST to the ingest service (origin=argos).
      env {
        name  = "SHAW_INGEST_URL"
        value = "https://${azurerm_container_app.ingest.ingress[0].fqdn}/v1/bursts"
      }
      env {
        name  = "SHAW_ORIGIN"
        value = "argos"
      }
      # Management is optional; local mode logs telemetry and still flows audio.
      env {
        name  = "SHAW_MGMT_MODE"
        value = "local"
      }
      # Empty = whole roster; set to a comma list (e.g. "SH002,SH006") to scope.
      env {
        name  = "SHAW_STATIONS"
        value = var.shaw_stations
      }
      # Catch-up headroom: pull a WINDOW larger than the POLL interval so each
      # poll advances more than real-time and the per-station cursor can recover
      # after a stall. With window==poll the cursor can only ever track or fall
      # behind (never catch up), which let live stations drift hours behind. 120s
      # window / 15s poll = up to 8x real-time until it reaches the QST frontier.
      env {
        name  = "SHAW_WINDOW_SECONDS"
        value = tostring(var.shaw_window_seconds)
      }
      env {
        name  = "SHAW_POLL_INTERVAL_S"
        value = tostring(var.shaw_poll_interval_s)
      }
      env {
        name  = "SHAW_LAG_SECONDS"
        value = tostring(var.shaw_lag_seconds)
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].container[0].env]
  }
}

variable "shaw_bridge_image" {
  type    = string
  default = ""
}

variable "shaw_window_seconds" {
  description = "Audio pulled per poll. Must exceed shaw_poll_interval_s to give the cursor catch-up headroom (else it drifts behind and can't recover)."
  type        = number
  default     = 120
}

variable "shaw_poll_interval_s" {
  description = "Seconds between polls per station."
  type        = number
  default     = 15
}

variable "shaw_lag_seconds" {
  description = "How far behind real time to pull (QST clip-availability margin). Kept tight to stay close to live; the bridge waits on a partial frontier sliver rather than skipping it, so a small lag is lossless."
  type        = number
  default     = 20
}

variable "shaw_stations" {
  description = "Comma-separated SH ids to pull (empty = whole roster)."
  type        = string
  default     = ""
}

# --- QST (Shaw) credentials. Pass at apply from yamnet-drone-detector/.env. ---
variable "qst_kc_url" {
  type    = string
  default = "https://auth.project-argos.com"
}
variable "qst_realm" {
  type    = string
  default = "qst"
}
variable "qst_client_id" {
  type    = string
  default = ""
}
variable "qst_client_secret" {
  description = "QST Keycloak client secret. Empty disables the Shaw bridge app entirely."
  type        = string
  default     = ""
  sensitive   = true
}
variable "qst_api_base" {
  type    = string
  default = "https://qst.project-argos.com"
}

output "shaw_bridge_app" {
  value = length(azurerm_container_app.shaw_bridge) > 0 ? azurerm_container_app.shaw_bridge[0].name : "(disabled — no qst_client_secret)"
}
