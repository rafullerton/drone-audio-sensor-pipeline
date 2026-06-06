# AST voice-filter — long-running Container App (no ingress).
#
# The privacy/PII gate AHEAD of the detector and archiver. Producers (ingest,
# simulator) write to audio_bursts_raw; this is its SOLE consumer. It forwards
# non-voice bursts to audio_bursts (what the detector / archiver / resampler
# read) and DROPS voice bursts from Redis (XDEL + an audio-free audit record) so
# human speech is never archived or AE-scored.
#
# KEDA scales on the audio_bursts_raw backlog. Like the workers it pulls via the
# admin-cred registry fallback and ignores image changes (roll with
# `az containerapp update --image`).

locals {
  ast_filter_image = var.ast_filter_image != "" ? var.ast_filter_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "ast_filter" {
  name                         = "drone-audio-ast-filter"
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
    max_replicas = var.ast_filter_max_replicas

    container {
      name = "ast-filter"
      # Sized for real AST (Audio Spectrogram Transformer) CPU inference per
      # 5-second burst; KEDA scales out on raw-stream backlog if it falls behind.
      image  = local.ast_filter_image
      cpu    = var.ast_filter_cpu
      memory = var.ast_filter_memory

      env {
        name        = "AST_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "AST_SOURCE_STREAM"
        value = "audio_bursts_raw"
      }
      env {
        name  = "AST_SINK_STREAM"
        value = "audio_bursts"
      }
      env {
        name  = "AST_VOICE_MODE"
        value = "auto"
      }
      env {
        name  = "AST_VOICE_THRESHOLD"
        value = tostring(var.ast_voice_threshold)
      }
      # Voice removals -> kind=voice detections in Cosmos (passwordless via the
      # shared managed identity; same account-scoped Cosmos Data Contributor as
      # the validator). NOT placed on the `detections` stream, so TAK is excluded.
      env {
        name  = "AST_COSMOS_ENABLED"
        value = "true"
      }
      env {
        name  = "AST_COSMOS_ENDPOINT"
        value = azurerm_cosmosdb_account.detections.endpoint
      }
      env {
        name  = "AST_COSMOS_DATABASE"
        value = azurerm_cosmosdb_sql_database.main.name
      }
      env {
        name  = "AST_COSMOS_CONTAINER"
        value = azurerm_cosmosdb_sql_container.detections.name
      }
      env {
        name  = "AST_COSMOS_SIM_TTL_SECONDS"
        value = tostring(var.cosmos_sim_ttl_seconds)
      }
      env {
        name  = "AST_COSMOS_PROD_TTL_SECONDS"
        value = tostring(var.cosmos_prod_ttl_seconds)
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.ingest.client_id
      }
    }

    custom_scale_rule {
      name             = "raw-backlog"
      custom_rule_type = "redis-streams"
      metadata = {
        host                = local.redis_host
        port                = tostring(local.redis_port)
        stream              = "audio_bursts_raw"
        consumerGroup       = "ast"
        pendingEntriesCount = "50"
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

variable "ast_filter_image" {
  type    = string
  default = ""
}

variable "ast_filter_max_replicas" {
  type    = number
  default = 6
}

variable "ast_filter_cpu" {
  description = "vCPU for the AST filter. Real AST inference is CPU-heavy; 2.0 keeps per-burst latency low."
  type        = number
  default     = 2.0
}

variable "ast_filter_memory" {
  description = "Memory for the AST filter. torch + the AST checkpoint need headroom."
  type        = string
  default     = "4Gi"
}

variable "ast_voice_threshold" {
  description = "Drop a burst as voice when its voice score >= this (0-1). 0.5 with the real AST model (after window-tiling, clear speech scores high) cleanly separates speech from drone/environmental audio. Raise for more conservative PII removal."
  type        = number
  default     = 0.5
}

output "ast_filter_app" {
  value = azurerm_container_app.ast_filter.name
}
