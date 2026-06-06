# Split-on-receive resampler — long-running Container App (no ingress).
#
# Consumes the (post-voice-filter) audio_bursts (16k) and writes an antialiased
# 8 kHz copy to audio_bursts_8k via soxr — the stream the review live spectrogram
# taps and an 8k-preferring detector could read. Own consumer group, so it never
# steals from the detector/archiver. Single replica keeps it simple; KEDA scales
# on backlog if needed.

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
    min_replicas = 1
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

    custom_scale_rule {
      name             = "bursts-backlog"
      custom_rule_type = "redis-streams"
      metadata = {
        host                = local.redis_host
        port                = tostring(local.redis_port)
        stream              = "audio_bursts"
        consumerGroup       = "resampler"
        pendingEntriesCount = "100"
        enableTLS           = "true"
        databaseIndex       = "0"
      }
      authentication {
        secret_name       = "redis-password"
        trigger_parameter = "password"
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}

variable "resampler_image" {
  type    = string
  default = ""
}

variable "resampler_max_replicas" {
  type    = number
  default = 3
}

output "resampler_app" {
  value = azurerm_container_app.resampler.name
}
