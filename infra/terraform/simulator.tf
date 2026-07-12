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
#
# ON/OFF: count-gated on simulator_enabled (default false = staged/off). A
# no-ingress, no-scale-rule app can't be driven to zero replicas (min_replicas=0
# leaves 1 running), so "off" means the app resource doesn't exist; the image
# stays in ACR and `-var=simulator_enabled=true` recreates it. Producers write
# to audio_bursts; the voice gate scores it as a parallel consumer of that stream.
#
# STATUS 2026-07-02: kept in the repo (code + baked Shaw clips under
# tools/simulator/data/, tracked via Git LFS) but DISABLED in the cloud — the live app
# was removed on 2026-07-02. Stays off unless specifically needed; re-enable with
# `-var=simulator_enabled=true` (or `az containerapp create` from the ACR image).

locals {
  simulator_image = var.simulator_image != "" ? var.simulator_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "simulator" {
  count                        = var.simulator_enabled ? 1 : 0
  name                         = "drone-audio-simulator"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  tags                         = merge(var.tags, { tier = "test" }) # TEST-ONLY — see docs/TEST_COMPONENTS.md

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
    # Exactly one replica — the fleet is one process driving the virtual fleet;
    # it must never scale out (that would duplicate every device).
    min_replicas = 1
    max_replicas = 1

    container {
      name  = "simulator"
      image = local.simulator_image
      # 2 vCPU / 4 GiB: at 500 devices the sim must FLAC-encode ~100 bursts/s to
      # actually drive the load (0.5 vCPU only sufficed for ~50). It generates the
      # test traffic; the pipeline downstream is what we're stressing.
      cpu    = 2.0
      memory = "4Gi"

      env {
        name        = "SIM_REDIS_URL"
        secret_name = "redis-url"
      }
      # Fan-out stream the detector/resampler/archiver read; the voice gate scores
      # it as a parallel consumer (no pre-filter stream anymore — see ast_filter.tf).
      env {
        name  = "SIM_REDIS_STREAM"
        value = "audio_bursts"
      }
      # Must match INGEST_REDIS_MAXLEN — the lowest producer maxlen wins the trim.
      env {
        name  = "SIM_REDIS_MAXLEN"
        value = tostring(var.simulator_redis_maxlen)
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
      # Per-burst probability a device injects a real 16 kHz drone positive
      # (random mode). At a 5 s cadence (720 bursts/hr) ~0.0012 ≈ 1 confirmable
      # detection/sensor/hour — kept low so the load test isn't flooded.
      env {
        name  = "SIM_FLEET_DRONE_PROB"
        value = tostring(var.simulator_drone_prob)
      }
      env {
        name  = "SIM_ORIGIN"
        value = "sim"
      }
      # Baked Shaw replay clips (ambient, 8 kHz) + real 16 kHz drone positives
      # injected on a scheduled "drone" — see tools/simulator/Dockerfile.
      env {
        name  = "SIM_AUDIO_SAMPLE_CLIP_DIR"
        value = "/app/data/sim_clips"
      }
      env {
        name  = "SIM_AUDIO_REAL_CLIP_DIR"
        value = "/app/data/sim_positives"
      }
      # Per-device sample-clip overrides: JSON {device_id: dir}. e.g. BLANTONS-002
      # streams the baked 4h Shaw-empty recording instead of the shared sim_clips.
      env {
        name  = "SIM_AUDIO_SAMPLE_CLIP_DIR_OVERRIDES"
        value = var.simulator_clip_dir_overrides
      }
    }
  }

  depends_on = [azurerm_role_assignment.ingest_acr_pull]
  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].container[0].env]
  }
}

variable "simulator_image" {
  type    = string
  default = ""
}

variable "simulator_enabled" {
  description = "On/off switch. false = staged but shut down (app destroyed, image kept in ACR); true = running. Never runs >1 replica."
  type        = bool
  default     = false
}

variable "simulator_fleet_size" {
  description = "Number of virtual devices the simulator drives (one container, N async devices). build_fleet spreads them across 10 US bases; local mgmt mode -> they self-register via the AST audio heartbeat (no IoT Hub). origin=sim -> archiver skips them."
  type        = number
  default     = 500
}

variable "simulator_redis_maxlen" {
  description = "MAXLEN the simulator XADDs onto audio_bursts. Must match ingest_redis_maxlen (lowest producer maxlen wins the trim)."
  type        = number
  default     = 2000
}

variable "simulator_drone_mode" {
  description = "Fleet drone scheduling: round_robin, random, all_noise, all_drone. Use 'random' with simulator_drone_prob for a bounded positive-injection rate."
  type        = string
  default     = "random"
}

variable "simulator_clip_dir_overrides" {
  description = "Per-device sample-clip dirs as JSON {device_id: dir}. Empty -> all devices use the shared sim_clips. The override dirs must be baked into the image (tools/simulator/data/...)."
  type        = string
  default     = "{\"BLANTONS-002\":\"/app/data/sim_shaw_empty_4h\"}"
}

variable "simulator_drone_prob" {
  description = "Per-burst per-device probability of injecting a real drone positive (random mode). ~0.0012 at 5s cadence ≈ 1 confirmable detection/sensor/hour."
  type        = number
  default     = 0.0012
}

output "simulator_app" {
  value = var.simulator_enabled ? azurerm_container_app.simulator[0].name : "(disabled — simulator_enabled=false)"
}
