# Public-webcam live-audio bridge — long-running Container App (no ingress).
#
# Resolves a public live webcam (YouTube) with yt-dlp, decodes its audio to
# 16 kHz mono with ffmpeg, and POSTs 5-second FLAC bursts to the ingest service
# tagged origin=webcam — the same data path as a real phone. No external creds
# (public stream), so unlike the Shaw bridge there's no client secret; it's a
# plain on/off switch.
#
# ON/OFF: count-gated on webcam_bridge_enabled (default false = staged/off), same
# pattern as the simulator — a no-ingress, no-scale-rule app can't idle to zero,
# so "off" means the resource doesn't exist; the image stays in ACR and
# `-var=webcam_bridge_enabled=true` recreates it. Single replica: one process
# runs one thread per feed, so it must not scale out.

locals {
  webcam_bridge_image = var.webcam_bridge_image != "" ? var.webcam_bridge_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "webcam_bridge" {
  count = var.webcam_bridge_enabled ? 1 : 0

  name                         = "drone-audio-webcam-bridge"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  tags                         = merge(var.tags, { tier = "test" }) # TEST-ONLY — see docs/TEST_COMPONENTS.md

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

  dynamic "secret" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      name  = "acr-password"
      value = azurerm_container_registry.acr.admin_password
    }
  }

  template {
    # One process runs one thread per feed — never scale out.
    min_replicas = 1
    max_replicas = 1

    container {
      name   = "webcam-bridge"
      image  = local.webcam_bridge_image
      cpu    = 0.5
      memory = "1Gi"

      # Data plane: POST to the ingest service (origin=webcam).
      env {
        name  = "WEBCAM_INGEST_URL"
        value = "https://${azurerm_container_app.ingest.ingress[0].fqdn}/v1/bursts"
      }
      env {
        name  = "WEBCAM_ORIGIN"
        value = "webcam"
      }
      # Decode/resample every feed to phone-native 16 kHz.
      env {
        name  = "WEBCAM_TARGET_RATE"
        value = "16000"
      }
      # Management is optional; local mode logs telemetry and still flows audio.
      env {
        name  = "WEBCAM_MGMT_MODE"
        value = "local"
      }
      # Empty = whole feed roster; set to a comma list to scope.
      env {
        name  = "WEBCAM_FEEDS"
        value = var.webcam_feeds
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].container[0].env]
  }
}

variable "webcam_bridge_image" {
  type    = string
  default = ""
}

variable "webcam_bridge_enabled" {
  description = "On/off switch. false = staged but shut down (app destroyed, image kept in ACR); true = running. Never runs >1 replica."
  type        = bool
  default     = false
}

variable "webcam_feeds" {
  description = "Comma-separated feed device-ids to run (empty = whole roster)."
  type        = string
  default     = ""
}

output "webcam_bridge_app" {
  value = var.webcam_bridge_enabled ? azurerm_container_app.webcam_bridge[0].name : "(disabled — webcam_bridge_enabled=false)"
}
