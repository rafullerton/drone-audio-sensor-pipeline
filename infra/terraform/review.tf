# Review plane (QST analog) — operator spectrogram + signatures + detection map.
#
# Like `admin`, an external HTTPS Container App. Unlike admin it ALSO taps the
# Redis data plane for live audio (the /api/ws/live WebSocket), so it carries the
# redis-url secret. Reads detections + the signature library from Cosmos
# (passwordless via the shared managed identity, which already holds Cosmos Data
# Contributor account-wide). The browser does the FFT — no extra CPU here.
#
# min_replicas defaults to 1 (NOT scale-to-zero): the live spectrogram holds a
# long-lived WebSocket, which a scale-to-zero idle-down would drop. Set
# review_min_replicas=0 if you only use the REST views (detections/signatures).

locals {
  review_image = var.review_image != "" ? var.review_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "review" {
  name                         = "drone-audio-review"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  tags                         = var.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.ingest.id]
  }
  # ACR admin creds: grant_acr_pull=false means the managed identity has no
  # AcrPull, so use the documented admin-cred fallback (ACR has admin_enabled).
  # The identity above is still used for passwordless Cosmos auth.
  registry {
    server               = azurerm_container_registry.acr.login_server
    username             = azurerm_container_registry.acr.admin_username
    password_secret_name = "acr-password"
  }

  secret {
    name  = "redis-url"
    value = local.redis_url
  }
  secret {
    name  = "acr-password"
    value = azurerm_container_registry.acr.admin_password
  }

  ingress {
    external_enabled = true
    target_port      = 8080
    transport        = "auto" # Container Apps HTTP ingress carries the WebSocket
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = var.review_min_replicas
    max_replicas = var.review_max_replicas

    container {
      name   = "review"
      image  = local.review_image
      cpu    = 0.5
      memory = "1Gi"

      # data plane (live spectral streaming tap)
      env {
        name        = "REVIEW_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "REVIEW_LIVE_STREAM"
        value = "audio_bursts_8k" # resampler output; 8 kHz is plenty for display
      }

      # detection browse / map — the TTL'd detections container
      env {
        name  = "REVIEW_DETECTIONS_SOURCE"
        value = "cosmos"
      }
      env {
        name  = "REVIEW_COSMOS_ENDPOINT"
        value = azurerm_cosmosdb_account.detections.endpoint
      }
      env {
        name  = "REVIEW_COSMOS_DATABASE"
        value = azurerm_cosmosdb_sql_database.main.name
      }
      env {
        name  = "REVIEW_COSMOS_CONTAINER"
        value = azurerm_cosmosdb_sql_container.detections.name
      }

      # signature library — the separate, NO-TTL container (durable)
      env {
        name  = "REVIEW_SIGNATURES_SOURCE"
        value = "cosmos"
      }
      env {
        name  = "REVIEW_SIGNATURES_CONTAINER"
        value = azurerm_cosmosdb_sql_container.signatures.name
      }

      env {
        name  = "REVIEW_REQUIRE_AUTH"
        value = tostring(var.review_require_auth)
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
