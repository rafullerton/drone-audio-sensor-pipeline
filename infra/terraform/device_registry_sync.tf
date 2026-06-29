# device_registry_sync — scheduled Container App Job that reconciles the live
# sensors:audio heartbeat into the Cosmos `devices` registry (the canonical
# per-sensor identity + location store QST reads). Runs on a cron, diffs the
# heartbeat against the registry, and upserts only new/changed devices — curated
# docs (the seed's roster/enrollment entries) and locked docs are preserved.
#
# A Job (not an always-on app) because it's periodic batch work: exactly one run
# per trigger, off the hot path, independent of any service's lifecycle. Same
# shared managed identity as the rest (account-scoped Cosmos Data Contributor).
#
# ⚠️ DEPLOYED OUT-OF-BAND (2026-06-29): this Job was created live via `az` (real
# state was unavailable from a fresh checkout). It is NOT in Terraform state yet
# — a `terraform apply` here would try to RE-CREATE it. Import it first; commands
# + context in docs/OUT_OF_BAND_RESOURCES.md.

locals {
  device_registry_sync_image = var.device_registry_sync_image != "" ? var.device_registry_sync_image : var.worker_placeholder_image
}

resource "azurerm_container_app_job" "device_registry_sync" {
  name                         = "drone-device-registry-sync"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  location                     = data.azurerm_resource_group.rg.location
  replica_timeout_in_seconds   = 300
  replica_retry_limit          = 1
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.ingest.id]
  }

  schedule_trigger_config {
    cron_expression          = var.device_registry_sync_cron
    parallelism              = 1
    replica_completion_count = 1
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
  dynamic "secret" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      name  = "acr-password"
      value = azurerm_container_registry.acr.admin_password
    }
  }

  template {
    container {
      name   = "device-registry-sync"
      image  = local.device_registry_sync_image
      cpu    = 0.25
      memory = "0.5Gi"

      env {
        name        = "REGISTRY_SYNC_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "REGISTRY_SYNC_HEARTBEAT_HASH"
        value = "sensors:audio"
      }
      # Cosmos `devices` registry (passwordless via the shared managed identity).
      env {
        name  = "REGISTRY_SYNC_COSMOS_ENDPOINT"
        value = azurerm_cosmosdb_account.detections.endpoint
      }
      env {
        name  = "REGISTRY_SYNC_COSMOS_DATABASE"
        value = azurerm_cosmosdb_sql_database.main.name
      }
      env {
        name  = "REGISTRY_SYNC_DEVICES_CONTAINER"
        value = azurerm_cosmosdb_sql_container.devices.name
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
    ignore_changes = [template[0].container[0].image]
  }
}

variable "device_registry_sync_image" {
  type    = string
  default = ""
}

# Every 10 minutes — "somewhat up to date" without churn (steady state writes
# nothing; only new devices / coordinate changes produce upserts).
variable "device_registry_sync_cron" {
  type    = string
  default = "*/10 * * * *"
}

output "device_registry_sync_job" {
  value = azurerm_container_app_job.device_registry_sync.name
}
