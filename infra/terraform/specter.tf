# Specter — parallel 16 kHz detection branch (evaluation, opt-in).
#
# Phantom (production) runs GANON at 8 kHz: resampler -> audio_bursts_8k ->
# detector -> detection_candidates -> validator (ganon-v6p) -> detections.
#
# Specter runs a SECOND, isolated branch straight off the 16 kHz stream so the
# validator sees the full 0–8 kHz band the 8 kHz path throws away:
#
#   audio_bursts (16k) -> detector-16k -> detection_candidates_16k
#                      -> validator "Specter" -> detections_specter
#
# It is fully parallel: own consumer groups (never steals Phantom's candidates),
# own candidate + detections streams, and — critically — it publishes to
# `detections_specter`, NOT the shared `detections` stream, so the TAK publisher
# does NOT double-fire on it. The admin reads both, tagged by the `validator`
# field (ganon-v6p vs specter).
#
# GANON needs no code/config change: `default_decimation=1`, so proc_fs follows
# the candidate rate — feed it 16 kHz candidates and it processes at 16 kHz. It
# starts on the CURRENT 8 kHz template bank (a valid 0–4 kHz baseline that proves
# the plumbing); swap in a 16 kHz-authored bank via VALIDATOR_GANON_V4_BANK /
# _CONFIG to actually gain the 4–8 kHz band — no infra change.
#
# Gated by var.enable_specter (default false): merging this file changes nothing
# until you flip the flag and apply.

# ---------- detector-16k (Angels Envy on the 16 kHz stream) ----------
resource "azurerm_container_app" "detector_16k" {
  count                        = var.enable_specter ? 1 : 0
  name                         = "drone-audio-detector-16k"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.ingest.id]
  }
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
    min_replicas = var.specter_min_replicas
    max_replicas = var.specter_max_replicas

    container {
      name   = "detector"
      image  = local.detector_image
      cpu    = var.detector_cpu
      memory = var.detector_memory
      env {
        name        = "DETECTOR_REDIS_URL"
        secret_name = "redis-url"
      }
      # Read the raw 16 kHz stream (NOT audio_bursts_8k) — the whole point.
      env {
        name  = "DETECTOR_SOURCE_STREAM"
        value = "audio_bursts"
      }
      # Own consumer group on audio_bursts: independent of archiver/resampler
      # (and of the 8 kHz detector, which reads a different stream).
      env {
        name  = "DETECTOR_GROUP"
        value = "detector-16k"
      }
      # Emit 16 kHz candidates to a SEPARATE stream so Phantom is untouched.
      env {
        name  = "DETECTOR_CANDIDATES_STREAM"
        value = "detection_candidates_16k"
      }
      env {
        name  = "DETECTOR_PRIMARY_MODEL"
        value = "angels-envy"
      }
      env {
        name  = "DETECTOR_PRIMARY_MODE"
        value = "auto"
      }
      env {
        name  = "DETECTOR_THRESHOLD"
        value = "0.5"
      }
      env {
        name  = "DETECTOR_MODEL_NAME"
        value = "angels-envy"
      }
      # Skip anything that isn't genuinely 16 kHz: 8 kHz Shaw/QST bursts share
      # `audio_bursts` and must NOT enter the Specter (16 kHz) branch — the 8 kHz
      # Phantom path handles them via audio_bursts_8k.
      env {
        name  = "DETECTOR_MIN_SAMPLE_RATE"
        value = "16000"
      }
    }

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

# ---------- validator "Specter" (GANON at 16 kHz) ----------
resource "azurerm_container_app" "validator_specter" {
  count                        = var.enable_specter ? 1 : 0
  name                         = "drone-audio-validator-specter"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.ingest.id]
  }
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
    min_replicas = var.specter_min_replicas
    max_replicas = var.specter_max_replicas

    container {
      name   = "validator"
      image  = local.validator_image
      cpu    = 0.5
      memory = "1Gi"
      env {
        name        = "VALIDATOR_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "VALIDATOR_BACKEND"
        value = "ganon-v4"
      }
      # Tag stamped on the `validator` field so the dashboard tells the two apart.
      env {
        name  = "VALIDATOR_GANON_V4_NAME"
        value = var.specter_name
      }
      # Read the 16 kHz candidates on its OWN group -> sees every one in parallel.
      env {
        name  = "VALIDATOR_CANDIDATES_STREAM"
        value = "detection_candidates_16k"
      }
      env {
        name  = "VALIDATOR_GROUP"
        value = "validator-specter"
      }
      # Publish to a SEPARATE stream: keeps TAK (which reads `detections`) from
      # double-firing on the eval branch. The admin reads this too.
      env {
        name  = "VALIDATOR_DETECTIONS_STREAM"
        value = "detections_specter"
      }
      # GANON runs at 16 kHz automatically (default_decimation=1 -> proc_fs =
      # candidate rate). Mirror Phantom's LIVE cascade detection config + bank so
      # Specter is an apples-to-apples "Phantom at 16 kHz". Swap _BANK to a
      # 16 kHz-authored bank to actually gain the 4–8 kHz band.
      env {
        name  = "VALIDATOR_GANON_V4_DET_CONFIG"
        value = "cascade_shaw_drone_8.2WAV_s1_0.5.json"
      }
      env {
        name  = "VALIDATOR_GANON_V4_BANK"
        value = "templates_shaw_drones_2temps.npz"
      }
      env {
        name  = "VALIDATOR_KILO_METHOD"
        value = "mean"
      }
      env {
        name  = "VALIDATOR_KILO_THRESHOLD"
        value = "0.55"
      }
      env {
        name  = "VALIDATOR_COSMOS_ENABLED"
        value = "true"
      }
      env {
        name  = "VALIDATOR_COSMOS_ENDPOINT"
        value = azurerm_cosmosdb_account.detections.endpoint
      }
      env {
        name  = "VALIDATOR_COSMOS_DATABASE"
        value = azurerm_cosmosdb_sql_database.main.name
      }
      env {
        name  = "VALIDATOR_COSMOS_CONTAINER"
        value = azurerm_cosmosdb_sql_container.detections.name
      }
      env {
        name  = "VALIDATOR_COSMOS_SIM_TTL_SECONDS"
        value = tostring(var.cosmos_sim_ttl_seconds)
      }
      env {
        name  = "VALIDATOR_COSMOS_PROD_TTL_SECONDS"
        value = tostring(var.cosmos_prod_ttl_seconds)
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.ingest.client_id
      }
    }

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
