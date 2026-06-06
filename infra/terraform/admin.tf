# Admin dashboard — scale-to-zero Container App (human-driven, not a hot path).
#
# Reads detections from Cosmos (passwordless via the managed identity, which
# already holds Cosmos Data Contributor) and derives the device list from recent
# detections. To command real devices, set ADMIN_DEVICES_SOURCE=iothub and
# supply an IoT Hub service connection string secret once a hub exists.

locals {
  admin_image = var.admin_image != "" ? var.admin_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "admin" {
  name                         = "drone-audio-admin"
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
  dynamic "secret" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      name  = "acr-password"
      value = azurerm_container_registry.acr.admin_password
    }
  }
  # Redis for the Sensors page audio-delivery heartbeats (written by the AST gate).
  secret {
    name  = "redis-url"
    value = local.redis_url
  }
  # IoT Hub service conn string for the Registered/Status device registry
  # (DEVICES_SOURCE=iothub). Pass at apply; empty -> falls back to local mode.
  dynamic "secret" {
    for_each = var.admin_iothub_connection_string != "" ? [1] : []
    content {
      name  = "iothub-conn"
      value = var.admin_iothub_connection_string
    }
  }

  ingress {
    external_enabled = true
    target_port      = 8080
    transport        = "auto"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    # Scale to zero — the admin UI is human-driven; HTTP ingress wakes it.
    min_replicas = 0
    max_replicas = 2

    container {
      name   = "admin"
      image  = local.admin_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "ADMIN_DETECTIONS_SOURCE"
        value = "cosmos"
      }
      env {
        name  = "ADMIN_COSMOS_ENDPOINT"
        value = azurerm_cosmosdb_account.detections.endpoint
      }
      env {
        name  = "ADMIN_COSMOS_DATABASE"
        value = azurerm_cosmosdb_sql_database.main.name
      }
      env {
        name  = "ADMIN_COSMOS_CONTAINER"
        value = azurerm_cosmosdb_sql_container.detections.name
      }
      # Registry + connection state from IoT Hub when a conn string is supplied,
      # else detection-derived (local). The Sensors page is always audio-based.
      env {
        name  = "ADMIN_DEVICES_SOURCE"
        value = var.admin_iothub_connection_string != "" ? "iothub" : "local"
      }
      dynamic "env" {
        for_each = var.admin_iothub_connection_string != "" ? [1] : []
        content {
          name        = "ADMIN_IOTHUB_CONNECTION_STRING"
          secret_name = "iothub-conn"
        }
      }
      # Sensors page reads the AST gate's per-device audio heartbeats from Redis.
      env {
        name        = "ADMIN_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "ADMIN_REQUIRE_AUTH"
        value = tostring(var.admin_require_auth)
      }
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

variable "admin_iothub_connection_string" {
  description = "IoT Hub service connection string for the admin device registry (DEVICES_SOURCE=iothub). Empty -> detection-derived local mode. Pass at apply from `az iot hub connection-string show --policy-name service`."
  type        = string
  default     = ""
  sensitive   = true
}
