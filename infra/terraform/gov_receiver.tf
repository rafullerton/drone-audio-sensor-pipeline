# ============================================================================
# GOV BLOB->REDIS INGRESS — PERMANENT (blob/SAS path chosen 2026-07-02).
# The government feed uploads zip{json,wav} to the gov inbound blob; this receiver
# polls the blob, slices to 5 s FLAC bursts, and XADDs to audio_bursts. The A/B
# experiment concluded: the SAS/blob path is the production ingress; the DIRECT
# HTTP path (POST /gov/upload) is retained as an unused fallback.
#
# DO NOT TEAR DOWN. The Container App is TF-managed (imported into state
# 2026-07-02). Its image + env (incl. the RECV_SAS / RECV_ACCOUNT_KEY secrets)
# are set out-of-band and guarded by ignore_changes below, so a plain apply is a
# no-op — it will not revert or destroy the live receiver.
#
# BACKEND (out-of-band, NOT in TF state — PRESERVE, do not delete):
#   storage account  govinboundmchmr   ·   container  inbound
#   Sender auth is a 6-month container write-SAS (create+write, https-only,
#   expires 2027-01-02) delivered to the sender out-of-band (encrypted file +
#   separate passphrase) — NOT committed here. The receiver's poller lists/reads/
#   deletes with the account key (RECV_ACCOUNT_KEY), independent of the SAS.
#   Archiver keeps ARCHIVER_SKIP_ORIGINS = "sim,gov-noarchive": the SAS-path
#   origin "gov" IS archived; the direct-path origin "gov-noarchive" is not.
# ============================================================================

# Gov blob->Redis receiver, as a managed Container App. A background thread polls
# the gov inbound blob (SAS path -> device "<src>-SAS", origin "gov", archived);
# the retained DIRECT path (POST /gov/upload, Bearer = container SAS) tags
# "<src>-RDS", origin "gov-noarchive" (not archived). Both XADD 5 s FLAC bursts to
# audio_bursts. Single replica (one poller — avoid blob races). gov_account_key /
# gov_sas are passed at apply as the RECV_ACCOUNT_KEY / RECV_SAS secrets.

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
      # SAS/blob listener gate — TF-controlled (var.gov_poll_enabled). false = the
      # poller does NOT run, so uploaded *.zip blobs accumulate for inspection
      # (the DIRECT HTTP path still serves). Flip to true once packets are verified.
      env {
        name  = "RECV_POLL_ENABLED"
        value = var.gov_poll_enabled ? "1" : "0"
      }
    }
  }

  # Image + secrets (RECV_SAS / RECV_ACCOUNT_KEY / redis-url — set out-of-band at
  # apply/rotation) are managed outside TF: ignore drift so a plain apply never
  # reverts the image, blanks the secrets, or destroys the live receiver. `env` is
  # NOT ignored so the TF env block — including the RECV_POLL_ENABLED listener gate
  # — is the source of truth (the env here mirrors live exactly).
  lifecycle {
    ignore_changes = [
      template[0].container[0].image,
      secret,
    ]
  }
}

variable "gov_receiver_image" {
  description = "gov-receiver container image (ACR). Empty -> worker placeholder."
  type        = string
  default     = ""
}

variable "gov_poll_enabled" {
  description = "SAS/blob listener gate (RECV_POLL_ENABLED). true = poller LIVE (consumes *.zip from govinboundmchmr/inbound -> audio_bursts). Was paused 2026-07-02 for packet inspection; went LIVE 2026-07-03 after the payload fix (start_time->captured_ms, location, HNL01/Honolulu) was verified. Set false to pause again (blobs then accumulate)."
  type        = bool
  default     = true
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
