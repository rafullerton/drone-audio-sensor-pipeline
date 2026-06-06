# Drone-sensor fleet simulator — long-running Container App (no ingress).
#
# Writes 5-second FLAC bursts straight to the Redis data plane (the same
# audio_bursts stream the phones feed via ingest), tagged origin=sim so the
# archiver + Cosmos TTL treat it as throwaway. Single replica: the fleet is one
# process driving FLEET_SIZE virtual devices on a shared cadence, so it must NOT
# scale out (that would multiply the fleet). The Shaw replay clips are baked
# into the image at /app/data/sim_clips.
#
# Swap the image with `az containerapp update --image` (image is ignored by TF,
# matching the other services).

locals {
  simulator_image = var.simulator_image != "" ? var.simulator_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "simulator" {
  name                         = "drone-audio-simulator"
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
  dynamic "secret" {
    for_each = var.grant_acr_pull ? [] : [1]
    content {
      name  = "acr-password"
      value = azurerm_container_registry.acr.admin_password
    }
  }

  template {
    # The fleet IS the workload; it must never scale OUT (that would duplicate
    # every virtual device). simulator_replicas is the on/off switch: 0 = staged
    # but shut down (app/image/config retained), 1 = running. max stays 1.
    min_replicas = var.simulator_replicas
    max_replicas = 1

    container {
      name   = "simulator"
      image  = local.simulator_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name        = "SIM_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "SIM_REDIS_STREAM"
        value = "audio_bursts"
      }
      # IoT Hub management is optional for the sim; local mode logs telemetry and
      # still drives the data plane. Set iothub + mount per-device .conn files to
      # light the SIM devices up in the hub.
      env {
        name  = "SIM_MGMT_MODE"
        value = "local"
      }
      env {
        name  = "SIM_FLEET_SIZE"
        value = tostring(var.simulator_fleet_size)
      }
      env {
        name  = "SIM_FLEET_DRONE_MODE"
        value = var.simulator_drone_mode
      }
      env {
        name  = "SIM_ORIGIN"
        value = "sim"
      }
      # Baked Shaw replay clips (see simulator/Dockerfile).
      env {
        name  = "SIM_AUDIO_SAMPLE_CLIP_DIR"
        value = "/app/data/sim_clips"
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}

variable "simulator_image" {
  type    = string
  default = ""
}

variable "simulator_replicas" {
  description = "Simulator on/off switch: 0 = staged but shut down, 1 = running. Never >1 (the fleet is one process)."
  type        = number
  default     = 0
}

variable "simulator_fleet_size" {
  description = "Number of virtual devices the simulator drives."
  type        = number
  default     = 10
}

variable "simulator_drone_mode" {
  description = "Fleet drone scheduling: round_robin, random, all_noise, all_drone."
  type        = string
  default     = "round_robin"
}

output "simulator_app" {
  value = azurerm_container_app.simulator.name
}
