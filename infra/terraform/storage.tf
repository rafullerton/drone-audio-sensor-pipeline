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
    # No soft-delete retention: we want sim data to actually leave at 48h so the
    # cost proof is honest. Raise these for prod audit needs if required.
    delete_retention_policy {
      days = 1
    }
  }

  tags = var.tags
}

resource "azurerm_storage_container" "audio" {
  name                  = var.container_name
  storage_account_id    = azurerm_storage_account.audio.id
  container_access_type = "private"
}
