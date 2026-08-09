# Account-key live trigger for subscriptions where Microsoft.EventGrid cannot be
# registered. Blob Change Feed is durable and source-owned; this singular role
# converts fresh BlobCreated records into strict immutable jobs on the priority
# queue. Historical reconciliation remains a separate, lower-priority lane.

variable "blob_finalizer_changefeed_enabled" {
  description = "Run the account-key Blob Change Feed dispatcher for the active source."
  type        = bool
  default     = false
}

variable "blob_finalizer_changefeed_source_alias" {
  description = "Exactly one allowlisted Blob source alias consumed by the live Change Feed dispatcher."
  type        = string
  default     = ""

  validation {
    condition     = var.blob_finalizer_changefeed_source_alias == "" || can(regex("^[a-z0-9][a-z0-9-]{0,48}$", var.blob_finalizer_changefeed_source_alias))
    error_message = "blob_finalizer_changefeed_source_alias must be empty or a valid declared source alias."
  }
}

variable "blob_finalizer_changefeed_lookback_seconds" {
  description = "Bootstrap/replay horizon; older events bypass the live queue and remain reconciliation work."
  type        = number
  default     = 1800

  validation {
    condition     = var.blob_finalizer_changefeed_lookback_seconds >= 300 && var.blob_finalizer_changefeed_lookback_seconds <= 3600 && floor(var.blob_finalizer_changefeed_lookback_seconds) == var.blob_finalizer_changefeed_lookback_seconds
    error_message = "blob_finalizer_changefeed_lookback_seconds must be an integer from 300 through 3600."
  }
}

variable "blob_finalizer_changefeed_page_size" {
  description = "Maximum Change Feed events committed before advancing the durable cursor."
  type        = number
  default     = 1000

  validation {
    condition     = var.blob_finalizer_changefeed_page_size >= 100 && var.blob_finalizer_changefeed_page_size <= 5000 && floor(var.blob_finalizer_changefeed_page_size) == var.blob_finalizer_changefeed_page_size
    error_message = "blob_finalizer_changefeed_page_size must be an integer from 100 through 5000."
  }
}

variable "blob_finalizer_changefeed_poll_seconds" {
  description = "Idle poll interval for newly consumable Change Feed pages."
  type        = number
  default     = 10

  validation {
    condition     = var.blob_finalizer_changefeed_poll_seconds >= 2 && var.blob_finalizer_changefeed_poll_seconds <= 60 && floor(var.blob_finalizer_changefeed_poll_seconds) == var.blob_finalizer_changefeed_poll_seconds
    error_message = "blob_finalizer_changefeed_poll_seconds must be an integer from 2 through 60."
  }
}

locals {
  blob_finalizer_changefeed_source_known = contains(
    keys(var.blob_finalizer_sources),
    var.blob_finalizer_changefeed_source_alias,
  )
  blob_finalizer_changefeed_source_allowed = contains(
    var.blob_finalizer_source_allowlist,
    var.blob_finalizer_changefeed_source_alias,
  )
}

resource "azurerm_container_app" "blob_finalizer_changefeed" {
  count = (
    var.blob_finalizer_infrastructure_enabled &&
    var.blob_finalizer_changefeed_enabled &&
    local.blob_finalizer_mode_active
  ) ? 1 : 0

  name                         = "drone-audio-finalizer-feed"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  tags                         = merge(var.tags, { plane = "blob-finalizer-live-dispatch" })

  registry {
    server               = azurerm_container_registry.acr.login_server
    username             = azurerm_container_registry.acr.admin_username
    password_secret_name = "acr-password"
  }

  secret {
    name  = "acr-password"
    value = sensitive(azurerm_container_registry.acr.admin_password)
  }
  secret {
    name = "source-connection-string"
    value = sensitive(
      data.azurerm_storage_account.blob_finalizer_source[var.blob_finalizer_changefeed_source_alias].primary_connection_string
    )
  }
  secret {
    name  = "queue-connection-string"
    value = sensitive(azurerm_storage_account.blob_finalizer_queue[0].primary_connection_string)
  }
  secret {
    name  = "redis-url"
    value = local.redis_url
  }

  template {
    min_replicas                     = 1
    max_replicas                     = 1
    termination_grace_period_seconds = 60

    container {
      name   = "changefeed-dispatcher"
      image  = local.blob_finalizer_image
      cpu    = 1
      memory = "2Gi"

      command = ["python", "-m", "blob_finalizer.changefeed"]

      env {
        name  = "FINALIZER_CHANGEFEED_ENABLED"
        value = "true"
      }
      env {
        name  = "FINALIZER_CHANGEFEED_SOURCE_ALIAS"
        value = var.blob_finalizer_changefeed_source_alias
      }
      env {
        name  = "FINALIZER_CHANGEFEED_SOURCE_ACCOUNT"
        value = data.azurerm_storage_account.blob_finalizer_source[var.blob_finalizer_changefeed_source_alias].name
      }
      env {
        name  = "FINALIZER_CHANGEFEED_SOURCE_CONTAINER"
        value = var.blob_finalizer_sources[var.blob_finalizer_changefeed_source_alias].container_name
      }
      env {
        name        = "FINALIZER_CHANGEFEED_SOURCE_CONNECTION_STRING"
        secret_name = "source-connection-string"
      }
      env {
        name        = "FINALIZER_CHANGEFEED_QUEUE_CONNECTION_STRING"
        secret_name = "queue-connection-string"
      }
      env {
        name  = "FINALIZER_CHANGEFEED_QUEUE_NAME"
        value = azurerm_storage_queue.blob_finalizer_live_jobs[0].name
      }
      env {
        name  = "FINALIZER_QUEUE_NAME"
        value = azurerm_storage_queue.blob_finalizer_jobs[0].name
      }
      env {
        name        = "FINALIZER_CHANGEFEED_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "FINALIZER_CHANGEFEED_CURSOR_KEY"
        value = "blob-finalizer:changefeed:${var.blob_finalizer_changefeed_source_alias}:cursor:v1"
      }
      env {
        name  = "FINALIZER_CHANGEFEED_LOOKBACK_S"
        value = tostring(var.blob_finalizer_changefeed_lookback_seconds)
      }
      env {
        name  = "FINALIZER_CHANGEFEED_PAGE_SIZE"
        value = tostring(var.blob_finalizer_changefeed_page_size)
      }
      env {
        name  = "FINALIZER_CHANGEFEED_POLL_S"
        value = tostring(var.blob_finalizer_changefeed_poll_seconds)
      }
    }
  }

  depends_on = [
    azurerm_storage_queue.blob_finalizer_live_jobs,
  ]

  lifecycle {
    precondition {
      condition     = local.blob_finalizer_account_key_auth
      error_message = "The Change Feed dispatcher is intentionally account-key-only."
    }
    precondition {
      condition     = local.blob_finalizer_changefeed_source_known && local.blob_finalizer_changefeed_source_allowed
      error_message = "The Change Feed source alias must be declared and allowlisted."
    }
    precondition {
      condition     = local.blob_finalizer_image_pinned
      error_message = "The Change Feed dispatcher requires the same immutable finalizer image digest as its workers."
    }
  }
}

output "blob_finalizer_changefeed_app" {
  description = "Live Change Feed dispatcher app name, or empty while disabled."
  value       = length(azurerm_container_app.blob_finalizer_changefeed) == 1 ? azurerm_container_app.blob_finalizer_changefeed[0].name : ""
}
