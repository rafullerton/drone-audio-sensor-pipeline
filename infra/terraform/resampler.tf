# Split-on-receive resampler — long-running Container App (no ingress).
#
# Consumes the (post-voice-filter) audio_bursts (16k) and writes an antialiased
# 8 kHz copy to audio_bursts_8k via soxr (a general 16k->8k downsampler).
#
# APP DELETED 2026-07-13 (its only consumer, the Kilo 8k detector, was deleted for
# good). The code (resampler/) + this recipe are KEPT for a possible QST/8k revival
# — QST/Argos sensors are 8 kHz, so if a QST-style source ever returns and something
# needs a shared 8k ring again, redeploy:
#   scripts/deploy_service.sh drone-audio-resampler resampler   # then set env:
#   RESAMPLER_SOURCE_STREAM=audio_bursts RESAMPLER_DEST_STREAM=audio_bursts_8k \
#   RESAMPLER_TARGET_RATE=8000 DEST_MAXLEN=2000   (last live: resampler:secfix-v2, 0.5 CPU / 1 GiB)
# Own consumer group, so it never steals from the detector/archiver.

locals {
  resampler_image = var.resampler_image != "" ? var.resampler_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "resampler" {
  name                         = "drone-audio-resampler"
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
  secret {
    name  = "redis-password"
    value = azurerm_redis_cache.data.primary_access_key
  }
  dynamic "secret" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      name  = "acr-password"
      value = azurerm_container_registry.acr.admin_password
    }
  }

  template {
    min_replicas = var.resampler_min_replicas
    max_replicas = var.resampler_max_replicas

    container {
      name   = "resampler"
      image  = local.resampler_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name        = "RESAMPLER_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "RESAMPLER_SOURCE_STREAM"
        value = "audio_bursts"
      }
      env {
        name  = "RESAMPLER_DEST_STREAM"
        value = "audio_bursts_8k"
      }
      env {
        name  = "RESAMPLER_TARGET_RATE"
        value = "8000"
      }
    }

    # CPU-based autoscaling (see detector note in workers.tf) — the pendingEntries
    # scaler never reached its threshold under prompt-ack consumers.
    custom_scale_rule {
      name             = "cpu-load"
      custom_rule_type = "cpu"
      metadata = {
        type  = "Utilization"
        value = "65"
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].container[0].env]
  }
}

variable "resampler_image" {
  type    = string
  default = ""
}

variable "resampler_min_replicas" {
  type    = number
  default = 1
}

variable "resampler_max_replicas" {
  type    = number
  default = 3
}

output "resampler_app" {
  value = azurerm_container_app.resampler.name
}
