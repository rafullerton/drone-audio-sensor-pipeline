# Hourly audio archiver — long-running Container App (no ingress).
#
# Consumes audio_bursts in parallel with the voice scorer and batches an hour of
# FLAC per device into the audio Blob container under sim/ or prod/ by origin —
# the prefixes the storage lifecycle rules (storage.tf) key off: sim -> Cold ->
# delete ~48h, prod -> Hot -> Cool(1d) -> Archive after 60d since last read.
#
# Single steady-state replica (min=max=1). Container Apps may still overlap old
# and new revisions during rollout; the first schema-v2 rollout must explicitly
# stop/drain the pre-v2 replica before starting the new image (README). Auth to
# Blob uses the account-key connection string (a secret).

locals {
  archiver_image = var.archiver_image != "" ? var.archiver_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "archiver" {
  name                         = "drone-audio-archiver"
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
    # One hourly batcher owns the stream — never scale out.
    min_replicas = 1
    max_replicas = 1

    container {
      name  = "archiver"
      image = local.archiver_image
      # Hour merges can simultaneously retain existing/incoming FLAC plus
      # bounded decoded and re-encoded PCM. Match the 256-MiB publisher budget
      # with the same 4-GiB memory envelope used by OWA/finalizer.
      cpu    = 2
      memory = "4Gi"

      env {
        name        = "ARCHIVER_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "ARCHIVER_REDIS_STREAM"
        value = "audio_bursts"
      }
      env {
        name  = "ARCHIVER_REDIS_BATCH_COUNT"
        value = tostring(var.archiver_redis_batch_count)
      }
      env {
        name  = "ARCHIVER_MAIN_BYPASS_VOICE"
        value = "false"
      }
      env {
        name  = "ARCHIVER_EXTRA_STREAMS"
        value = var.archiver_extra_streams
      }
      env {
        name  = "ARCHIVER_SEGMENTS_STREAM"
        value = var.archiver_segments_stream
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
      # Origins to NEVER archive (acked + dropped, no blob/catalog write). The
      # 500-sensor simulator (origin=sim) would otherwise churn the blob store;
      # detection still runs on its bursts, only the archive write is skipped.
      env {
        name  = "ARCHIVER_SKIP_ORIGINS"
        value = var.archiver_skip_origins
      }
      # Manifests under their own prefix (kept online; never archived).
      env {
        name  = "ARCHIVER_MANIFEST_PREFIX"
        value = var.manifest_prefix
      }
      # Durable pre-ACK staging is a safety invariant, not an out-of-band rollout
      # toggle. Archiver env is Terraform-owned so plans also surface live drift.
      env {
        name  = "ARCHIVER_OUTBOX_ENABLED"
        value = "true"
      }
      env {
        name  = "ARCHIVER_OUTBOX_PREFIX"
        value = var.archiver_outbox_prefix
      }
      # Blob-source skip is a migration interlock, never inferred from origin or
      # stream. Missing/unknown modes still take the universal stream/outbox path.
      env {
        name  = "ARCHIVER_BLOB_SOURCE_SKIP_ENABLED"
        value = tostring(var.archiver_blob_source_skip_enabled)
      }
      env {
        name  = "ARCHIVER_BLOB_SOURCE_ALLOWLIST_JSON"
        value = local.archiver_blob_source_allowlist_json
      }
      # Cosmos audio catalog (passwordless via the shared managed identity).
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
      # DefaultAzureCredential selects this user-assigned identity.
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

    # Image rollout remains operational/out-of-band. Environment is intentionally
    # NOT ignored: Terraform must detect/reconcile any drift that disables the
    # durable outbox or drops a declared source stream.
    ignore_changes = [template[0].container[0].image]
  }
}

variable "archiver_image" {
  type    = string
  default = ""
}

output "archiver_app" {
  value = azurerm_container_app.archiver.name
}
