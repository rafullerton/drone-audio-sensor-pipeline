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
    # Silero VAD is ~17 ms/burst, so a single small replica clears ~59 bursts/s
    # (~290 sensors). min=1 is ample for the current fleet; KEDA still scales out
    # toward max on PEL pressure. (The old AST transformer needed min=4 just to
    # keep up — see git history; that backlog/loss problem is gone with VAD.)
    min_replicas = var.ast_filter_min_replicas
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
      # audio_bursts MAXLEN: ast_filter is the stream's only producer, so this
      # IS the cap. Retention = maxlen / burst rate (1k sensors ≈ 200/s → 30 s
      # at 6000). Keep >= 30 s of headroom so a consumer stall never trims
      # undelivered bursts. ~25 KB/entry FLAC → 6000 ≈ 150 MB on the C1.
      env {
        name  = "AST_SINK_MAXLEN"
        value = tostring(var.ast_sink_maxlen)
      }
      env {
        name  = "AST_VOICE_MODE"
        value = "auto"
      }
      # silero (default, fast ONNX VAD) | ast (heavy transformer, deps not in image).
      env {
        name  = "AST_VOICE_BACKEND"
        value = "silero"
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

    # CPU-based autoscaling (see detector note in workers.tf): batch_count=10 vs
    # pendingEntriesCount=50 means the pending count never reaches the threshold,
    # so KEDA never scaled on the audio_bursts_raw backlog. Silero VAD is
    # compute-bound, so CPU utilization tracks load directly.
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
    ignore_changes = [template[0].container[0].image]
  }
}

variable "ast_filter_image" {
  type    = string
  default = ""
}

variable "ast_filter_min_replicas" {
  description = "Always-on voice-gate consumers. Silero VAD (~17 ms/burst) means one replica covers ~290 sensors on throughput, but min=2 keeps the data->detect latency tail down: it's the first hop, and a burst landing while the sole replica is mid-VAD would queue behind it (low-but-bursty traffic never trips KEDA). A warm pair absorbs micro-bursts and removes the restart gap. (Was 4 for the slow AST transformer.)"
  type        = number
  default     = 2
}

variable "ast_filter_max_replicas" {
  type    = number
  default = 6
}

variable "ast_sink_maxlen" {
  description = "MAXLEN for audio_bursts (ast_filter is the sole producer). 2000 ≈ 19 s retention at 500 sensors; mchmr.auto.tfvars carries 6000 for the 1k stress test (~30 s at 200 bursts/s)."
  type        = number
  default     = 2000
}

variable "ast_filter_cpu" {
  description = "vCPU for the voice filter. Silero VAD (ONNX, no torch) is light; 0.5 handles the current fleet with headroom. (Was 2.0 for the AST transformer.)"
  type        = number
  default     = 0.5
}

variable "ast_filter_memory" {
  description = "Memory for the voice filter. Silero VAD + onnxruntime is small; 1Gi is plenty. (Was 4Gi for torch + the AST checkpoint.)"
  type        = string
  default     = "1Gi"
}

variable "ast_voice_threshold" {
  description = "Drop a burst as voice when its score >= this (0-1). 0.5 is the standard Silero VAD speech-probability cut (clear speech ~0.99, drone/ambient/tones <0.15). Raise for more conservative PII removal (drop less)."
  type        = number
  default     = 0.5
}

output "ast_filter_app" {
  value = azurerm_container_app.ast_filter.name
}
