# AST voice-filter — long-running Container App (no ingress).
#
# The privacy/PII voice gate, now a SIDECAR: it's a PARALLEL consumer group on
# audio_bursts (alongside the detector / resampler / archiver), NOT an in-line
# relay ahead of them. Per burst it scores voice and writes a TTL'd verdict to a
# Redis key (voice:<msg_id>); the ARCHIVER joins that verdict at flush to strip
# voice-without-a-detection from the blob. It never forwards audio or deletes
# stream entries. This keeps the ~17 ms of voice scoring OFF the detection hot
# path — the detector reads audio_bursts the moment a producer XADDs it, instead
# of waiting for a raw->audio_bursts relay whose tag nobody reads until archive.
#
# Scales on CPU. Like the workers it pulls via the admin-cred registry fallback
# and ignores image changes (roll with `az containerapp update --image`).

locals {
  ast_filter_image = var.ast_filter_image != "" ? var.ast_filter_image : var.worker_placeholder_image
}

# NOTE: the Azure container-app + container are named `voice-filter` (renamed
# from `ast-filter` 2026-06-13). The `name` attribute is force-new, so the next
# `terraform apply` DESTROYS `drone-audio-ast-filter` and creates
# `drone-audio-voice-filter`. Safe: it's a stateless Redis consumer — the new
# replica rejoins the `ast`/`audio_bursts` consumer group on start. The TF
# resource label, variables (`ast_filter_*`), env prefix (`AST_*`), and source
# dir (`ast_filter/`) are intentionally left as-is (internal; not container-facing).
resource "azurerm_container_app" "ast_filter" {
  name                         = "drone-audio-voice-filter"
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
      name = "voice-filter"
      # Sized for real AST (Audio Spectrogram Transformer) CPU inference per
      # 5-second burst; KEDA scales out on raw-stream backlog if it falls behind.
      image  = local.ast_filter_image
      cpu    = var.ast_filter_cpu
      memory = var.ast_filter_memory

      env {
        name        = "AST_REDIS_URL"
        secret_name = "redis-url"
      }
      # Reads the shared fan-out stream as a parallel consumer group (`ast`).
      env {
        name  = "AST_SOURCE_STREAM"
        value = "audio_bursts"
      }
      # Per-burst voice verdict: SET voice:<audio_bursts-msg-id> = "<0|1>:<score>"
      # with this TTL; the archiver joins it by stream id at flush. TTL must exceed
      # the archiver's max bucket hold (hourly window + grace) — 3h is ample.
      # (audio_bursts MAXLEN is owned by the producers now — INGEST/SIM_REDIS_MAXLEN.)
      env {
        name  = "AST_VERDICT_PREFIX"
        value = "voice:"
      }
      env {
        name  = "AST_VERDICT_TTL_S"
        value = tostring(var.ast_verdict_ttl_s)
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
    # so KEDA never scaled on the consumer-group backlog. Silero VAD is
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
    ignore_changes = [template[0].container[0].image, template[0].container[0].env]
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

# DEPRECATED: audio_bursts is no longer produced by the voice gate (it's a
# parallel consumer now); the stream MAXLEN is owned by the producers
# (ingest_redis_maxlen / simulator_redis_maxlen). Kept declared so any lingering
# `ast_sink_maxlen=...` in a tfvars file doesn't error as an undeclared variable.
variable "ast_sink_maxlen" {
  description = "DEPRECATED / unused — audio_bursts MAXLEN now lives on the producers (ingest+simulator). Safe to remove from tfvars."
  type        = number
  default     = 2000
}

variable "ast_verdict_ttl_s" {
  description = "TTL (seconds) for each voice verdict key the gate writes (voice:<msg_id>). Must exceed the archiver's max bucket hold (hourly window + suppression grace) so the verdict is still present at flush. Default 3h."
  type        = number
  default     = 10800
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
