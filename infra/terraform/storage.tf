# Storage account + container for the hourly audio archive.
#
# Deploys into an EXISTING resource group (data-plane account is RG-scoped to
# where the operator has rights). Standard v2, LRS — audio archives don't need
# geo-redundancy; GRS would double storage cost for data we tier/delete anyway.

data "azurerm_resource_group" "rg" {
  name = var.resource_group_name
}

resource "azurerm_storage_account" "audio" {
  name                     = var.storage_account_name
  resource_group_name      = data.azurerm_resource_group.rg.name
  location                 = var.location
  account_tier             = "Standard"
  account_kind             = "StorageV2"
  account_replication_type = "LRS"
  access_tier              = "Hot" # default tier for blobs written without an explicit tier

  # Security posture for a Gov audio store.
  https_traffic_only_enabled      = true
  min_tls_version                 = "TLS1_2"
  allow_nested_items_to_be_public = false
  shared_access_key_enabled       = true # archiver may use a key; flip off once on managed identity

  blob_properties {
    # Track last-access time so the prod lifecycle can archive on "days since last
    # READ" instead of "days since write" — data that's re-analyzed for months stays
    # online (Cool) as long as it's being read; see lifecycle.tf prod rule. A read
    # (Get Blob) updates last-access at most once/24h; metadata reads (Get Blob
    # Properties, List Blobs — what tier_sync/catalog_tier_scan use) and Set Blob
    # Tier / rehydration do NOT. Enabled out-of-band via `az` on 2026-07-31.
    last_access_time_enabled = true

    # No soft-delete retention: we want sim data to actually leave at 48h so the
    # cost proof is honest. Raise these for prod audit needs if required.
    delete_retention_policy {
      days = 1
    }
  }

  tags = var.tags

  lifecycle {
    # The archive is irreplaceable production data. A stale/missing tfvars file
    # must fail a plan instead of turning a name drift into account destruction.
    prevent_destroy = true
  }
}

resource "azurerm_storage_container" "audio" {
  name                  = var.container_name
  storage_account_id    = azurerm_storage_account.audio.id
  container_access_type = "private"

  lifecycle {
    prevent_destroy = true
  }
}
