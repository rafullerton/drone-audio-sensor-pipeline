# Azure Cache for Redis — the memory-only data plane (audio_bursts stream +
# per-device hot state). TLS only; no persistence (no AOF/RDB), so audio never
# lands on disk — the deliberate posture from the design discussion.

# Variable here (rather than the shared vars file) to keep the compute-region
# override self-contained. Defaults to the data region; set to usgovtexas /
# usgovarizona to move the compute plane when usgovvirginia AKS is at capacity.
variable "compute_location" {
  description = "Region for the compute plane (Container Apps env + Redis). Defaults to var.location."
  type        = string
  default     = ""
}

locals {
  compute_location = var.compute_location != "" ? var.compute_location : var.location
}

resource "azurerm_redis_cache" "data" {
  name                 = var.redis_name
  resource_group_name  = data.azurerm_resource_group.rg.name
  location             = local.compute_location
  capacity             = var.redis_capacity
  family               = var.redis_family
  sku_name             = var.redis_sku_name
  non_ssl_port_enabled = false
  minimum_tls_version  = "1.2"

  redis_configuration {
    # Evict oldest stream entries under pressure rather than erroring — the
    # stream is already length-trimmed by producers; this is a backstop.
    maxmemory_policy = "allkeys-lru"
    # Persistence intentionally left off (Standard tier default) — memory only.
  }

  tags = var.tags
}

locals {
  redis_host = azurerm_redis_cache.data.hostname
  redis_port = azurerm_redis_cache.data.ssl_port
  # URL-encode the access key so '+' '/' '=' survive the rediss:// URL.
  redis_url = format(
    "rediss://:%s@%s:%d/0",
    urlencode(azurerm_redis_cache.data.primary_access_key),
    local.redis_host,
    local.redis_port,
  )
}
