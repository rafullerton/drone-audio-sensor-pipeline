# ============================================================================
# TEMPORARY A/B LATENCY HARNESS — REMOVE WHEN THE GOV INGRESS PATH IS CHOSEN.
# This receiver + its blob backend exist to compare SAS/blob vs direct/Redis
# ingress. It is NOT permanent infra. Once a single path wins, fold it into the
# normal feeder pattern and tear ALL of this down:
#
#   1. This container app (TF-managed):
#        terraform destroy -target=azurerm_container_app.gov_receiver
#        (or: az containerapp delete -g BattleLabAFTAC -n drone-audio-gov-receiver)
#      ...then delete this file + the gov_receiver_image/gov_account_key/gov_sas vars.
#
#   2. Out-of-band backend (created via `az`, NOT in TF state):
#        az storage account delete -n govinboundmchmr -g BattleLabAFTAC
#          (removes the inbound container + the gov-write SAS stored-access policy)
#        az storage container delete -n gov-inbound --account-name droneaudioarchmchmr
#          (the throwaway 7-day test SAS container; expires ~2026-06-27 anyway)
#
#   3. Revert the archiver env: ARCHIVER_SKIP_ORIGINS back to "sim"
#      (drop "gov-noarchive"), and remove any GOV-*-SAS / GOV-*-RDS rows from the
#      sensors:* Redis hashes + the device_slots/device_keys registry.
#
# NOTE: the storage account, container, stored-access policy, and SAS were created
# out-of-band, so `terraform destroy` will NOT remove them — do step 2 manually.
# ============================================================================

# Gov dual-path receiver — the SAS/blob vs direct/Redis A/B latency harness, as a
# managed Container App. EXTERNAL HTTP ingress = the DIRECT path (POST /gov/upload,
# Bearer = the container SAS); a background thread polls the gov blob for the SAS
# path. Both XADD 5 s FLAC bursts to audio_bursts, tagged "<src>-RDS" / "<src>-SAS"
# so per-device latency is comparable. Single replica (one poller — avoid blob races).
#
# The gov inbound storage account (govinboundmchmr) + container + stored access
# policy were created out-of-band; gov_account_key/gov_sas are passed at apply.

locals {
  gov_receiver_image = var.gov_receiver_image != "" ? var.gov_receiver_image : var.worker_placeholder_image
}

resource "azurerm_container_app" "gov_receiver" {
  name                         = "drone-audio-gov-receiver"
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
  secret {
    name  = "redis-url"
    value = local.redis_url
  }
  # Gov inbound blob account key (poller list/read/delete) + the container SAS
  # (sender's one secret + the DIRECT-path Bearer). Passed at apply from Key Vault.
  secret {
    name  = "gov-account-key"
    value = var.gov_account_key
  }
  secret {
    name  = "gov-sas"
    value = var.gov_sas
  }

  ingress {
    external_enabled = true
    target_port      = 8099
    transport        = "http"
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    # Single replica: the blob poller must be singular (no race on download/delete),
    # and it can't scale to zero or polling stops.
    min_replicas = 1
    max_replicas = 1

    container {
      name   = "gov-receiver"
      image  = local.gov_receiver_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name        = "RECV_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name        = "RECV_ACCOUNT_KEY"
        secret_name = "gov-account-key"
      }
      env {
        name        = "RECV_SAS"
        secret_name = "gov-sas"
      }
      env {
        name  = "RECV_ACCOUNT"
        value = "govinboundmchmr"
      }
      env {
        name  = "RECV_CONTAINER"
        value = "inbound"
      }
      env {
        name  = "RECV_STREAM"
        value = "audio_bursts"
      }
      env {
        name  = "RECV_MAXLEN"
        value = "2000"
      }
      env {
        name  = "RECV_POLL_S"
        value = "3"
      }
    }
  }
}

variable "gov_receiver_image" {
  description = "gov-receiver container image (ACR). Empty -> worker placeholder."
  type        = string
  default     = ""
}

variable "gov_account_key" {
  description = "govinboundmchmr storage account key (poller list/read/delete on the inbound container). Pass at apply from Key Vault."
  type        = string
  default     = ""
  sensitive   = true
}

variable "gov_sas" {
  description = "inbound container SAS token (gov-write policy) — the sender's one secret + the DIRECT-path Bearer. Pass at apply."
  type        = string
  default     = ""
  sensitive   = true
}

output "gov_receiver_fqdn" {
  value = azurerm_container_app.gov_receiver.ingress[0].fqdn
}
