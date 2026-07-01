# TAK CoT test receiver — drone-audio-tak-receiver.
# Internal TCP ingress on 8087 (reached app-to-app by BARE NAME + exposedPort,
# like the old FTS core). Accepts newline-delimited CoT from tak_publisher
# (sink=tak, TAKPUB_TAK_HOST=drone-audio-tak-receiver), parses it, and XADDs to
# the Redis 'cot_received' stream which the admin "TAK" tab reads. Test rig — no
# external ingress, single replica (one listener), count-gated on the image.

locals {
  tak_receiver_image = var.tak_receiver_image != "" ? var.tak_receiver_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "tak_receiver" {
  count                        = var.tak_receiver_enabled ? 1 : 0
  name                         = "drone-audio-tak-receiver"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  # TEST-ONLY component (tier=test) — left behind in a production run; see
  # docs/TEST_COMPONENTS.md. Disable with tak_receiver_enabled=false.
  tags = merge(var.tags, { tier = "test" })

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
  secret {
    name  = "redis-url"
    value = local.redis_url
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
    # Production keeps min=1 so the TCP CoT listener is always live (scale-from-
    # zero on a raw TCP connect is unreliable). R&D can set 0 to save the idle
    # replica when nothing is sending CoT (tak_publisher sink=drop).
    min_replicas = var.tak_receiver_min_replicas
    max_replicas = 1

    container {
      name   = "tak-receiver"
      image  = local.tak_receiver_image
      cpu    = 0.25
      memory = "0.5Gi"
      env {
        name        = "TAKRX_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "TAKRX_STREAM"
        value = "cot_received"
      }
      env {
        name  = "TAKRX_MAXLEN"
        value = "500"
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].container[0].env]
  }
}

variable "tak_receiver_enabled" {
  description = "On/off for the TAK CoT test receiver."
  type        = bool
  default     = true
}

variable "tak_receiver_image" {
  type    = string
  default = ""
}

variable "tak_receiver_min_replicas" {
  description = "Min replicas for the TAK CoT receiver. Default 1 (production: always live). R&D overrides to 0 in mchmr.auto.tfvars to idle it."
  type        = number
  default     = 1
}
