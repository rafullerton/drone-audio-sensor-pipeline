# Worker services: detector (AE), validator (Kilo Lani), tak_publisher.
#
# These are internal Container Apps — Redis-stream consumers with NO ingress.
# KEDA scales each on its input stream's backlog (pending entries for the app's
# consumer group), so the detector scales with ingest, the CPU-heavy validator
# scales out on candidate backlog, and tak_publisher tracks the detections
# stream. Default sink for tak_publisher is "drop" (no TAK endpoint yet).
#
# Real models: swap the image (TF + Angels Envy head for the detector; Kilo Lani
# CNN for the validator) and set PRIMARY_MODE=real.

locals {
  detector_image      = var.detector_image != "" ? var.detector_image : var.worker_placeholder_image
  validator_image     = var.validator_image != "" ? var.validator_image : var.worker_placeholder_image
  tak_publisher_image = var.tak_publisher_image != "" ? var.tak_publisher_image : var.worker_placeholder_image
}

# ---------- detector (Angels Envy) ----------
resource "azurerm_container_app" "detector" {
  name                         = "drone-audio-detector"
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
    min_replicas = var.detector_min_replicas
    max_replicas = var.detector_max_replicas

    container {
      name = "detector"
      # Sized for real Angels Envy (YAMNet + Keras head) CPU inference; KEDA
      # scales out on audio backlog. Mock mode needs far less but this is safe.
      image  = local.detector_image
      cpu    = var.detector_cpu
      memory = var.detector_memory
      env {
        name        = "DETECTOR_REDIS_URL"
        secret_name = "redis-url"
      }
      # AE (YAMNet, 16k) reads audio_bursts; Kilo (8k) reads audio_bursts_8k.
      env {
        name  = "DETECTOR_SOURCE_STREAM"
        value = var.detector_primary_model == "kilo" ? "audio_bursts_8k" : "audio_bursts"
      }
      env {
        name  = "DETECTOR_PRIMARY_MODEL"
        value = var.detector_primary_model
      }
      env {
        name  = "DETECTOR_PRIMARY_MODE"
        value = "auto"
      }
      # Gate fires on seconds-over-threshold. AE native cut 0.5; Kilo 0.35.
      env {
        name  = "DETECTOR_THRESHOLD"
        value = var.detector_primary_model == "kilo" ? "0.35" : "0.5"
      }
      env {
        name  = "DETECTOR_MODEL_NAME"
        value = var.detector_primary_model == "kilo" ? "kilo-lani" : "angels-envy"
      }
    }

    custom_scale_rule {
      name             = "audio-backlog"
      custom_rule_type = "redis-streams"
      metadata = {
        host = local.redis_host
        port = tostring(local.redis_port)
        # MUST match DETECTOR_SOURCE_STREAM (the stream the detector consumes),
        # else KEDA watches a stream the detector never reads and never scales
        # on its real backlog. Was hardcoded audio_bursts_8k (Kilo-era) while AE
        # reads audio_bursts -> detector never scaled out -> latency blew up at
        # high load. Now tracks the model like the source stream does.
        stream              = var.detector_primary_model == "kilo" ? "audio_bursts_8k" : "audio_bursts"
        consumerGroup       = "detector"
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

# ---------- validator (Kilo Lani) — CPU-heavy ----------
resource "azurerm_container_app" "validator" {
  name                         = "drone-audio-validator"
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
    min_replicas = var.validator_min_replicas
    max_replicas = var.validator_max_replicas

    container {
      name  = "validator"
      image = local.validator_image
      # Kilo validator (TF 2.21) peaks ~440 MiB under real candidate load and is
      # only invoked on AE candidates (low volume) -> right-sized to 0.5/1.0Gi.
      cpu    = 0.5
      memory = "1Gi"
      env {
        name        = "VALIDATOR_REDIS_URL"
        secret_name = "redis-url"
      }
      # Stage-2 backend: kilo (default, Kilo Lani CNN confirming the AE first
      # pass) | mock. The independent template matcher runs as its own service.
      env {
        name  = "VALIDATOR_BACKEND"
        value = var.validator_backend
      }
      # Label stamped on each detection's `validator` field so the dashboard shows
      # which GANON confirmed it. Bump per version (env-driven, no rebuild). NOTE
      # the VALIDATOR_ prefix — bare GANON_V4_* env is IGNORED by the validator's
      # config (_env reads VALIDATOR_<name>); same footgun applies to the v6
      # cascade config (VALIDATOR_GANON_V4_DET_CONFIG / _BANK) when activated.
      env {
        name  = "VALIDATOR_GANON_V4_NAME"
        value = var.ganon_v4_name
      }
      # Kilo numerics. per_clip_mean norm makes Kilo level-invariant (fixed mu=-14
      # was Argos-sensor calibrated and scored ~0 on the hotter live/phone audio).
      # method=mean + thr=0.55 rejects phone ambient (mean tops ~0.49) while a
      # SUSTAINED drone clears it; method=max over-fired on single spurious
      # windows. Tunable here without a rebuild via `containerapp update
      # --set-env-vars` (note the VALIDATOR_ prefix — bare KILO_* is ignored).
      env {
        name  = "VALIDATOR_KILO_METHOD"
        value = "mean"
      }
      env {
        name  = "VALIDATOR_KILO_THRESHOLD"
        value = "0.55"
      }
      # Cosmos detections store (Firestore parity). DefaultAzureCredential uses
      # the user-assigned identity selected by AZURE_CLIENT_ID.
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

    # Scale sooner (small pending count) — the validator is slow, so spread candidates
    # across replicas rather than queueing them behind one.
    custom_scale_rule {
      name             = "candidate-backlog"
      custom_rule_type = "redis-streams"
      metadata = {
        host          = local.redis_host
        port          = tostring(local.redis_port)
        stream        = "detection_candidates"
        consumerGroup = "validator"
        # Must exceed the validator's read batch_count (8) so a normal in-flight
        # batch doesn't itself trip a scale-up — KEDA was over-scaling to 3
        # replicas at ~4 candidates/min because 5 < 8. 20 only scales out on a
        # genuine backlog (>20 pending).
        pendingEntriesCount = "20"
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

# ---------- tak_publisher ----------
resource "azurerm_container_app" "tak_publisher" {
  name                         = "drone-audio-tak-publisher"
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
    min_replicas = var.tak_publisher_min_replicas
    max_replicas = var.tak_publisher_max_replicas

    container {
      name   = "tak-publisher"
      image  = local.tak_publisher_image
      cpu    = 0.25
      memory = "0.5Gi"
      env {
        name        = "TAKPUB_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "TAKPUB_SINK"
        value = var.tak_sink
      }
    }

    custom_scale_rule {
      name             = "detections-backlog"
      custom_rule_type = "redis-streams"
      metadata = {
        host          = local.redis_host
        port          = tostring(local.redis_port)
        stream        = "detections"
        consumerGroup = "tak-publisher"
        # Above the tak_publisher read batch_count (16) so an in-flight batch
        # doesn't trip scale-up on its own.
        pendingEntriesCount = "32"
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
