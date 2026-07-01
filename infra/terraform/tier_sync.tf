# tier_sync — keep the Cosmos audio_catalog `tier` field accurate.
#
# The catalog records each segment's tier at write time. Backfill segments are
# written straight to Archive (terminal), but live segments are written Hot and
# the daily lifecycle pass ages them Hot->Cool->Archive, so their stored `tier`
# drifts. This service periodically reads each segment's ACTUAL blob tier (a
# metadata read — no rehydration, even for Archive) and patches drifted docs.
#
# Event Grid (BlobTierChanged -> queue) would be more immediate, but
# Microsoft.EventGrid isn't registered on this RG-scoped subscription, so we
# poll. Tiers only move on the once-daily lifecycle pass, so an hourly reconcile
# keeps the catalog accurate well within a day. Tiny (0.25 vCPU); blob via the
# account-key connection string, Cosmos via the shared managed identity.

locals {
  tier_sync_image = var.tier_sync_image != "" ? var.tier_sync_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "tier_sync" {
  name                         = "drone-audio-tier-sync"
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
    # One reconciler; it sleeps between passes (no need to scale).
    min_replicas = 1
    max_replicas = 1

    container {
      name   = "tier-sync"
      image  = local.tier_sync_image
      cpu    = 0.25
      memory = "0.5Gi"
      env {
        name        = "TIERSYNC_BLOB_CONNECTION_STRING"
        secret_name = "blob-connection-string"
      }
      env {
        name  = "TIERSYNC_COSMOS_ENDPOINT"
        value = azurerm_cosmosdb_account.detections.endpoint
      }
      env {
        name  = "TIERSYNC_COSMOS_DATABASE"
        value = azurerm_cosmosdb_sql_database.main.name
      }
      env {
        name  = "TIERSYNC_COSMOS_CONTAINER"
        value = azurerm_cosmosdb_sql_container.audio_catalog.name
      }
      env {
        name  = "TIERSYNC_RECONCILE_INTERVAL"
        value = tostring(var.tier_sync_interval_seconds)
      }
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

variable "tier_sync_image" {
  type    = string
  default = ""
}

variable "tier_sync_interval_seconds" {
  description = "Reconcile cadence. Tiers move on the daily lifecycle pass, so hourly (3600) keeps the catalog accurate within a day at trivial cost. 0 = single pass then exit."
  type        = number
  default     = 3600
}

output "tier_sync_app" {
  value = azurerm_container_app.tier_sync.name
}
