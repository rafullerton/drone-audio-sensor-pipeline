# FreeTAKServer (FTS) — the TAK endpoint for tak_publisher + an operator web UI.
#
# Two Container Apps (images imported from ghcr.io/freetakteam into ACR via
# `az acr import`, NOT built from this repo):
#
#   drone-audio-fts     — FTS core. INTERNAL TCP ingress on 8087 (CoT: the
#                         tak_publisher's TakSink connects here, plain TCP —
#                         TAKPUB_TAK_USE_TLS=false). The UI also needs the FTS
#                         REST API (19023), which azurerm 4.60 can't express
#                         (no additionalPortMappings support) — it is patched
#                         OUT OF BAND after create (see ports note below), and
#                         `ignore_changes = [ingress]` keeps later applies from
#                         stripping it.
#   drone-audio-fts-ui  — FreeTAKServer-UI (Flask). EXTERNAL HTTPS ingress on
#                         5000. Talks to the core's REST API at the internal
#                         FQDN:19023. Default login admin/password — CHANGE IT
#                         in the UI after first login.
#
# PORTS PATCH (run once after create/recreate; TF ignores ingress thereafter):
#   az containerapp show -g BattleLabAFTAC -n drone-audio-fts -o yaml > /tmp/fts.yaml
#   # add under properties.configuration.ingress:
#   #   additionalPortMappings:
#   #     - external: false
#   #       targetPort: 19023
#   #       exposedPort: 19023
#   az containerapp update -g BattleLabAFTAC -n drone-audio-fts --yaml /tmp/fts.yaml
#
# State (FTS SQLite under /opt/fts) is EPHEMERAL — a replica restart loses
# mission/data-package state. CoT relay + UI status need nothing persistent;
# mount Azure Files later if persistence starts to matter.

locals {
  fts_image    = var.fts_image != "" ? var.fts_image : "${azurerm_container_registry.acr.login_server}/fts/freetakserver:latest"
  fts_ui_image = var.fts_ui_image != "" ? var.fts_ui_image : "${azurerm_container_registry.acr.login_server}/fts/ui:latest"
  # TCP-ingress apps are reached from other apps in the environment by BARE
  # APP NAME + exposedPort (the .internal.<domain> FQDN is the HTTP path and
  # does not route raw TCP).
  fts_internal_fqdn = "drone-audio-fts"
  fts_ui_fqdn       = "drone-audio-fts-ui.${azurerm_container_app_environment.env.default_domain}"
}

resource "random_password" "fts_secret_key" {
  length  = 32
  special = false
}

resource "random_password" "fts_websocket_key" {
  length  = 32
  special = false
}

resource "azurerm_container_app" "fts" {
  count = var.fts_enabled ? 1 : 0

  name                         = "drone-audio-fts"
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
  dynamic "secret" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      name  = "acr-password"
      value = azurerm_container_registry.acr.admin_password
    }
  }

  ingress {
    external_enabled = false
    transport        = "tcp"
    target_port      = 8087
    exposed_port     = 8087
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    # Single stateful process (SQLite + in-memory routing) — never scale out.
    min_replicas = 1
    max_replicas = 1

    container {
      name   = "fts"
      image  = local.fts_image
      cpu    = 1.0
      memory = "2Gi"

      env {
        name  = "FTS_COT_PORT"
        value = "8087"
      }
      env {
        name  = "FTS_API_PORT"
        value = "19023"
      }
      # Addresses ANNOUNCED to clients (data packages etc.) — the internal FQDN.
      env {
        name  = "FTS_DP_ADDRESS"
        value = local.fts_internal_fqdn
      }
      env {
        name  = "FTS_USER_ADDRESS"
        value = local.fts_internal_fqdn
      }
      # BIND address of the REST API (like the UI's FTS_UI_EXPOSED_IP, this is
      # what the service listens on — an app-name value resolves to the ingress
      # envoy, the bind fails, and every API call gets connection-reset).
      env {
        name  = "FTS_API_ADDRESS"
        value = "0.0.0.0"
      }
      # The core's internal ZMQ fabric stays inside the one container.
      env {
        name  = "FTS_ROUTING_PROXY_SUBSCRIBE_IP"
        value = "127.0.0.1"
      }
      env {
        name  = "FTS_ROUTING_PROXY_PUBLISHER_IP"
        value = "127.0.0.1"
      }
      env {
        name  = "FTS_ROUTING_PROXY_SERVER_IP"
        value = "127.0.0.1"
      }
      env {
        name  = "FTS_INTEGRATION_MANAGER_PULLER_ADDRESS"
        value = "127.0.0.1"
      }
      env {
        name  = "FTS_INTEGRATION_MANAGER_PUBLISHER_ADDRESS"
        value = "127.0.0.1"
      }
      env {
        name  = "FTS_SECRET_KEY"
        value = random_password.fts_secret_key.result
      }
      env {
        name  = "FTS_WEBSOCKET_KEY"
        value = random_password.fts_websocket_key.result
      }
      env {
        name  = "FTS_CONNECTION_MESSAGE"
        value = "Drone Audio Sensor TAK endpoint (FTS)"
      }
      env {
        name  = "FTS_COT_TO_DB"
        value = "True"
      }
      env {
        name  = "FTS_LOG_LEVEL"
        value = "info"
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    # ingress: the 19023 additionalPortMappings patch lives out of band.
    ignore_changes = [template[0].container[0].image, ingress]
  }
}

resource "azurerm_container_app" "fts_ui" {
  count = var.fts_enabled ? 1 : 0

  name                         = "drone-audio-fts-ui"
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
  dynamic "secret" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      name  = "acr-password"
      value = azurerm_container_registry.acr.admin_password
    }
  }

  ingress {
    # Traffic lands on the nginx sidecar (8081), which routes /socket.io + the
    # CapitalCase FTS REST paths to the core and everything else to Flask.
    external_enabled = true
    target_port      = 8081
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    # Flask app with a local SQLite — single replica.
    min_replicas = 1
    max_replicas = 1

    # Browser-facing proxy (see fts_proxy/nginx.conf): the UI has ONE host knob
    # used by both its server-side REST calls and the browser-side socket.io
    # JS, so FTS_IP must be this app's public FQDN — the proxy fans it back out.
    container {
      name   = "fts-proxy"
      image  = "${azurerm_container_registry.acr.login_server}/fts-proxy:secfix-v1"
      cpu    = 0.25
      memory = "0.5Gi"
    }

    container {
      name   = "fts-ui"
      image  = local.fts_ui_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "FTS_IP"
        value = local.fts_ui_fqdn
      }
      env {
        name  = "FTS_API_PORT"
        value = "443"
      }
      env {
        name  = "FTS_API_PROTO"
        value = "https"
      }
      env {
        name  = "FTS_UI_PORT"
        value = "5000"
      }
      # The UI BINDS to this (eventlet.listen) — it must be a local interface,
      # not the public FQDN (which resolves to the ingress envoy, not the pod).
      env {
        name  = "FTS_UI_EXPOSED_IP"
        value = "0.0.0.0"
      }
      env {
        name  = "FTS_UI_WSKEY"
        value = random_password.fts_websocket_key.result
      }
      # FTS core's default REST API token; the UI authenticates with it.
      env {
        name  = "FTS_API_KEY"
        value = "Bearer token"
      }
      # /tmp: the image expects a volume at /home/freetak/data which we don't
      # mount — ephemeral UI DB means UI logins reset to default on restart.
      env {
        name  = "FTS_UI_SQLALCHEMY_DATABASE_URI"
        value = "sqlite:////tmp/FTSServer-UI.db"
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}

variable "fts_enabled" {
  description = "FreeTAKServer + web UI. Default ON — this is the standing TAK endpoint; tak_publisher's sink points here."
  type        = bool
  default     = true
}

variable "fts_image" {
  description = "Override for the FTS core image (default: ACR-imported ghcr.io/freetakteam/freetakserver)."
  type        = string
  default     = ""
}

variable "fts_ui_image" {
  description = "Override for the FTS UI image (default: ACR-imported ghcr.io/freetakteam/ui)."
  type        = string
  default     = ""
}

output "fts_cot_endpoint" {
  value = var.fts_enabled ? "${local.fts_internal_fqdn}:8087 (TCP CoT, internal)" : "(disabled — fts_enabled=false)"
}

output "fts_ui_url" {
  value = var.fts_enabled ? "https://${local.fts_ui_fqdn}" : "(disabled — fts_enabled=false)"
}
