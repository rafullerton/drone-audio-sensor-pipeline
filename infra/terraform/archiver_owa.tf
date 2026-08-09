# Dedicated OWA-ring archiver.
#
# OWA traffic has its own short-retention Redis stream and its own Container App
# so a busy acoustic ring cannot starve the primary/quad archive. The effective
# live cap is currently 10k entries (producer minimum). It uses a distinct outbox
# prefix because Redis message ids are unique only within one stream.
#
# The live app predates this resource. Before the first apply in the existing
# MCHMR state, import it (see README); do not let Terraform attempt to create a
# second resource with the same Azure name.

locals {
  archiver_owa_image = var.archiver_owa_image != "" ? var.archiver_owa_image : (var.archiver_image != "" ? var.archiver_image : var.worker_placeholder_image)
  archiver_owa_partition_policy_valid = (
    var.archiver_owa_partition_cutover_ms == 0 ?
    var.archiver_owa_pre_cutover_window_seconds == 0 :
    contains([900, 3600], var.archiver_owa_pre_cutover_window_seconds)
  )
}

resource "azurerm_container_app" "archiver_owa" {
  name                         = "drone-audio-archiver-owa"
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
    name  = "blob-connection-string"
    value = azurerm_storage_account.audio.primary_connection_string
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
    max_replicas = 1

    container {
      name   = "drone-audio-archiver-owa"
      image  = local.archiver_owa_image
      cpu    = 2
      memory = "4Gi"

      env {
        name        = "ARCHIVER_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "ARCHIVER_REDIS_STREAM"
        value = "audio_bursts_owa"
      }
      env {
        name  = "ARCHIVER_REDIS_BATCH_COUNT"
        value = tostring(var.archiver_redis_batch_count)
      }
      # OWA is a pre-vetted ring and has no matching audio_bursts voice verdict.
      # Stream ids are local, so never join it to a same-shaped voice:<id> key.
      env {
        name  = "ARCHIVER_MAIN_BYPASS_VOICE"
        value = "true"
      }
      env {
        name        = "ARCHIVER_BLOB_CONNECTION_STRING"
        secret_name = "blob-connection-string"
      }
      env {
        name  = "ARCHIVER_BLOB_CONTAINER"
        value = azurerm_storage_container.audio.name
      }
      env {
        name  = "ARCHIVER_MAX_ARCHIVE_PCM_BYTES"
        value = tostring(256 * 1024 * 1024)
      }
      env {
        name  = "ARCHIVER_SIM_PREFIX"
        value = var.sim_prefix
      }
      env {
        name  = "ARCHIVER_PROD_PREFIX"
        value = var.prod_prefix
      }
      env {
        name  = "ARCHIVER_MANIFEST_PREFIX"
        value = var.manifest_prefix
      }
      env {
        name  = "ARCHIVER_SKIP_ORIGINS"
        value = var.archiver_skip_origins
      }
      env {
        name  = "ARCHIVER_WINDOW_SECONDS"
        value = tostring(var.archiver_owa_window_seconds)
      }
      env {
        name  = "ARCHIVER_PRE_CUTOVER_WINDOW_SECONDS"
        value = tostring(var.archiver_owa_pre_cutover_window_seconds)
      }
      env {
        name  = "ARCHIVER_PARTITION_CUTOVER_MS"
        value = tostring(var.archiver_owa_partition_cutover_ms)
      }
      env {
        name  = "ARCHIVER_MAX_OPEN_SECONDS"
        value = tostring(var.archiver_owa_max_open_seconds)
      }
      env {
        name  = "ARCHIVER_VOICE_FAIL_CLOSED"
        value = "false"
      }
      env {
        name  = "ARCHIVER_OUTBOX_ENABLED"
        value = "true"
      }
      env {
        name  = "ARCHIVER_OUTBOX_PREFIX"
        value = var.outbox_prefix
      }
      env {
        name  = "ARCHIVER_BLOB_SOURCE_SKIP_ENABLED"
        value = tostring(var.archiver_blob_source_skip_enabled)
      }
      env {
        name  = "ARCHIVER_BLOB_SOURCE_ALLOWLIST_JSON"
        value = local.archiver_blob_source_allowlist_json
      }
      env {
        name  = "ARCHIVER_CATALOG_ENABLED"
        value = "true"
      }
      env {
        name  = "ARCHIVER_CATALOG_COSMOS_ENDPOINT"
        value = azurerm_cosmosdb_account.detections.endpoint
      }
      env {
        name  = "ARCHIVER_CATALOG_COSMOS_DATABASE"
        value = azurerm_cosmosdb_sql_database.main.name
      }
      env {
        name  = "ARCHIVER_CATALOG_COSMOS_CONTAINER"
        value = azurerm_cosmosdb_sql_container.audio_catalog.name
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.ingest.client_id
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    precondition {
      condition     = local.archiver_outbox_prefixes_valid
      error_message = "outbox_prefix and archiver_outbox_prefix must be non-empty and distinct; Redis message ids are stream-local."
    }
    precondition {
      condition     = local.archiver_owa_partition_policy_valid
      error_message = "OWA historical partition routing requires pre-cutover=0 with no cutover, or an explicit 900/3600-second width with a UTC-hour-aligned cutover."
    }
    precondition {
      condition     = local.blob_finalizer_mode_configuration_valid
      error_message = "Blob Finalizer mode is unsafe: require a trigger, immutable image, retention-only policy, and valid allowlist; shadow accepts only isolated copies, while active also requires generation protection and any live-gov consumers paused on an approved pinned image."
    }
    precondition {
      condition     = local.archiver_blob_source_skip_safe
      error_message = "Blob-source ACK/skip requires approved active finalization and a non-empty archiver allowlist fully contained in the finalizer allowlist."
    }
    precondition {
      condition     = local.blob_finalizer_queue_lease_valid
      error_message = "Blob Finalizer queue renewal cadence must be shorter than half its visibility lease."
    }
    precondition {
      condition     = local.archiver_redis_batch_headroom_safe
      error_message = "Archiver Redis batch count must remain strictly below every archiver Finalizer max_pending ceiling."
    }

    # Image rollout remains operational/out-of-band. Env is Terraform-owned so
    # a plan catches disabled-outbox or wrong-stream drift on the OWA path.
    ignore_changes = [template[0].container[0].image]
  }
}
