# Hourly audio archiver — long-running Container App (no ingress).
#
# Consumes the (post-voice-filter) audio_bursts stream and batches an hour of
# FLAC per device into the audio Blob container under sim/ or prod/ by origin —
# the prefixes the storage lifecycle rules (storage.tf) key off: sim -> Cold ->
# delete ~48h, prod -> Hot -> Cool(1d) -> Archive(30d).
#
# Single replica (min=max=1): the hourly batcher must own the stream so it
# produces one file per device-hour. Auth to Blob uses the account-key
# connection string (a secret), sidestepping the role-assignment wall.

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
      name   = "archiver"
      image  = local.archiver_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name        = "ARCHIVER_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "ARCHIVER_REDIS_STREAM"
        value = "audio_bursts"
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
    ignore_changes = [template[0].container[0].image, template[0].container[0].env]
  }
}

variable "archiver_image" {
  type    = string
  default = ""
}

output "archiver_app" {
  value = azurerm_container_app.archiver.name
}
