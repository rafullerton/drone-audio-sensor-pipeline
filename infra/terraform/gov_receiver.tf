# ============================================================================
# GOV BLOB->REDIS INGRESS — PERMANENT (blob/SAS path chosen 2026-07-02).
# The government feed uploads zip{json,wav} to the gov inbound blob; this receiver
# polls the blob, slices to 5 s FLAC bursts, and XADDs to audio_bursts. The A/B
# experiment concluded: the SAS/blob path is the production ingress; the DIRECT
# HTTP path (POST /gov/upload) is retained as an unused fallback.
#
# DO NOT TEAR DOWN. The Container App is TF-managed (imported into state
# 2026-07-02). Terraform owns its image and environment so the Blob-consumption
# interlock is reproducible; secret values remain rotation-managed and ignored.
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

# Gov blob->Redis dispatcher/direct receiver, as a managed Container App. A
# background dispatcher lists the gov inbound Blob source while enabled;
# the retained DIRECT path (POST /gov/upload, Bearer = container SAS) tags
# "<src>-RDS", origin "gov-noarchive" (not archived). Both XADD 5 s FLAC bursts to
# audio_bursts. Single replica (one poller — avoid blob races). gov_account_key /
# gov_sas are passed at apply as the RECV_ACCOUNT_KEY / RECV_SAS secrets.

locals {
  # Preserve the deployed legacy tag until an operator supplies the reviewed,
  # immutable gate-compatible image. Active live-source cutover rejects the tag.
  gov_receiver_image                  = var.gov_receiver_image != "" ? var.gov_receiver_image : "${azurerm_container_registry.acr.login_server}/gov-receiver:${var.gov_receiver_legacy_image_tag}"
  gov_worker_acr_password_secret_name = "${replace(azurerm_container_registry.acr.login_server, ".", "")}-${azurerm_container_registry.acr.admin_username}"
  gov_source_connection_string = sensitive(
    "DefaultEndpointsProtocol=https;AccountName=govinboundmchmr;AccountKey=${var.gov_account_key};EndpointSuffix=core.usgovcloudapi.net"
  )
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
      name   = "drone-audio-gov-receiver"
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
        value = "audio_bursts_owa"
      }
      env {
        name  = "RECV_MAXLEN"
        value = "20000"
      }
      env {
        name  = "RECV_POLL_S"
        value = "1"
      }
      env {
        name  = "RECV_MODE"
        value = "dispatch"
      }
      env {
        name  = "RECV_QUEUE"
        value = var.gov_worker_queue_name
      }
      # SAS/blob listener gate — TF-controlled (var.gov_poll_enabled). false = the
      # poller does NOT run, so uploaded *.zip blobs accumulate for inspection
      # (the DIRECT HTTP path still serves). Flip to true once packets are verified.
      env {
        name  = "RECV_POLL_ENABLED"
        value = var.gov_poll_enabled && local.gov_receiver_blob_consume_enabled ? "1" : "0"
      }
      # Consumption is the primary migration interlock. It is staged off before
      # active finalization; direct HTTP remains available on this same app.
      env {
        name  = "RECV_BLOB_CONSUME_ENABLED"
        value = tostring(local.gov_receiver_blob_consume_enabled)
      }
      env {
        name  = "RECV_SOURCE_DELETE_ENABLED"
        value = tostring(local.gov_receiver_source_delete_enabled)
      }
      env {
        name  = "RECV_ENQ_MARK_TTL_S"
        value = "604800"
      }
    }
  }

  # Terraform owns image + environment. This is required for an active cutover:
  # the same saved plan first rolls the reviewed gate-compatible digest and then
  # disables every Blob-consumption entry point. Secret values remain managed by
  # the apply/rotation workflow and are ignored to avoid blanking live values.
  lifecycle {
    ignore_changes = [secret]

    precondition {
      condition     = !var.gov_blob_consumption_paused || var.gov_worker_management_enabled
      error_message = "Pausing gov Blob consumption requires imported Terraform management of drone-audio-gov-worker."
    }
    precondition {
      condition = !var.gov_blob_consumption_paused || (
        local.gov_receiver_image_pinned &&
        local.gov_receiver_image_approved
      )
      error_message = "Pausing gov Blob consumption requires an approved immutable gov_receiver_image containing RECV_BLOB_CONSUME_ENABLED."
    }
  }
}

# The live KEDA worker predates this stack. Management is explicit/default-off:
# enable the address in disabled mode, import the existing app, and accept only
# a no-replacement plan. Once adopted, prevent_destroy makes disabling this flag
# a hard stop. Pausing removes the scaler and sets both replica floor and Blob
# consumption gate to zero/false before the finalizer may consume the live source.
resource "azurerm_container_app" "gov_worker" {
  count = var.gov_worker_management_enabled ? 1 : 0

  name                         = "drone-audio-gov-worker"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  tags                         = var.tags

  registry {
    server               = azurerm_container_registry.acr.login_server
    username             = azurerm_container_registry.acr.admin_username
    password_secret_name = local.gov_worker_acr_password_secret_name
  }

  secret {
    name  = "redis-url"
    value = local.redis_url
  }
  secret {
    name  = "gov-account-key"
    value = var.gov_account_key
  }
  secret {
    name  = "queue-conn"
    value = local.gov_source_connection_string
  }
  secret {
    name  = local.gov_worker_acr_password_secret_name
    value = azurerm_container_registry.acr.admin_password
  }

  template {
    min_replicas                     = local.gov_receiver_blob_consume_enabled ? 1 : 0
    max_replicas                     = local.gov_receiver_blob_consume_enabled ? var.gov_worker_max_replicas : 1
    polling_interval_in_seconds      = 30
    cooldown_period_in_seconds       = 300
    termination_grace_period_seconds = 120

    container {
      name   = "drone-audio-gov-worker"
      image  = local.gov_receiver_image
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "RECV_MODE"
        value = "worker"
      }
      env {
        name  = "RECV_BLOB_CONSUME_ENABLED"
        value = tostring(local.gov_receiver_blob_consume_enabled)
      }
      env {
        name  = "RECV_SOURCE_DELETE_ENABLED"
        value = tostring(local.gov_receiver_source_delete_enabled)
      }
      env {
        name        = "RECV_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name        = "RECV_ACCOUNT_KEY"
        secret_name = "gov-account-key"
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
        name  = "RECV_QUEUE"
        value = var.gov_worker_queue_name
      }
      env {
        name  = "RECV_WORKER_CONCURRENCY"
        value = tostring(var.gov_worker_concurrency)
      }
      env {
        name  = "RECV_MAXLEN"
        value = "10000"
      }
      env {
        name  = "RECV_ENQ_MARK_TTL_S"
        value = "604800"
      }
    }

    dynamic "custom_scale_rule" {
      for_each = local.gov_receiver_blob_consume_enabled ? [1] : []

      content {
        name             = "inbound-backlog"
        custom_rule_type = "azure-blob"
        metadata = {
          accountName       = "govinboundmchmr"
          blobContainerName = "inbound"
          blobCount         = tostring(var.gov_worker_blobs_per_replica)
          cloud             = "AzureUSGovernmentCloud"
        }

        authentication {
          secret_name       = "queue-conn"
          trigger_parameter = "connection"
        }
      }
    }
  }

  lifecycle {
    prevent_destroy = true
    ignore_changes  = [secret]

    precondition {
      condition = !var.gov_blob_consumption_paused || (
        local.gov_receiver_image_pinned &&
        local.gov_receiver_image_approved
      )
      error_message = "A paused gov worker requires the approved immutable consumption-gate image."
    }
  }
}

variable "gov_receiver_image" {
  description = "Terraform-owned gov dispatcher/worker image. Empty preserves the deployed legacy tag before migration; pausing or active live-gov cutover requires an approved immutable @sha256 reference."
  type        = string
  default     = ""
}

variable "gov_receiver_legacy_image_tag" {
  description = "Existing mutable gov-receiver tag preserved before image-gate migration. Never accepted for paused/active live-source cutover."
  type        = string
  default     = "soh-loc-v1"
}

variable "gov_receiver_blob_consume_gate_approved_images" {
  description = "Reviewed immutable image references proven to implement strict RECV_BLOB_CONSUME_ENABLED handling in poll, dispatch, and worker paths."
  type        = set(string)
  default     = []

  validation {
    condition = alltrue([
      for image in var.gov_receiver_blob_consume_gate_approved_images :
      can(regex("@sha256:[0-9a-f]{64}$", image))
    ])
    error_message = "Approved gov receiver images must be immutable @sha256 references."
  }
}

variable "gov_blob_consumption_paused" {
  description = "Stage both managed gov Blob consumers off before active live-source cutover. Requires an approved pinned image and imported gov worker management; direct HTTP remains available."
  type        = bool
  default     = false
}

variable "gov_source_delete_enabled" {
  description = "Explicit opt-in for the legacy gov Blob consumers to delete an exact source generation after Redis publication. Default false so a repository rebuild retains the only raw copy; active finalizer cutover forces the runtime gate false regardless."
  type        = bool
  default     = false
}

variable "gov_worker_management_enabled" {
  description = "Adopt the existing drone-audio-gov-worker into Terraform. Default false; enable in disabled mode and import the app before planning any cutover."
  type        = bool
  default     = false
}

variable "gov_worker_queue_name" {
  description = "Existing gov dispatcher/worker Storage Queue name."
  type        = string
  default     = "gov-inbound-events"
}

variable "gov_worker_concurrency" {
  description = "Per-replica legacy gov worker concurrency before cutover."
  type        = number
  default     = 4

  validation {
    condition     = var.gov_worker_concurrency >= 1 && floor(var.gov_worker_concurrency) == var.gov_worker_concurrency
    error_message = "gov_worker_concurrency must be a positive integer."
  }
}

variable "gov_worker_max_replicas" {
  description = "Maximum legacy gov workers before cutover. Paused mode removes its scaler and forces zero replicas."
  type        = number
  default     = 8

  validation {
    condition     = var.gov_worker_max_replicas >= 1 && floor(var.gov_worker_max_replicas) == var.gov_worker_max_replicas
    error_message = "gov_worker_max_replicas must be a positive integer."
  }
}

variable "gov_worker_blobs_per_replica" {
  description = "Existing azure-blob KEDA threshold before cutover."
  type        = number
  default     = 50

  validation {
    condition     = var.gov_worker_blobs_per_replica >= 1 && floor(var.gov_worker_blobs_per_replica) == var.gov_worker_blobs_per_replica
    error_message = "gov_worker_blobs_per_replica must be a positive integer."
  }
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

output "gov_worker_app" {
  description = "Imported legacy gov worker name, or empty while management remains intentionally disabled."
  value       = var.gov_worker_management_enabled ? azurerm_container_app.gov_worker[0].name : ""
}
