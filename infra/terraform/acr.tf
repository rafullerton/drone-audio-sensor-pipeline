# Azure Container Registry for the ingest (and future service) images.
# admin_enabled provides a credentials fallback if managed-identity AcrPull
# can't be granted (no role-assignment rights); the preferred path is the
# user-assigned identity + AcrPull below.

resource "azurerm_container_registry" "acr" {
  name                = var.acr_name
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = var.location
  sku                 = var.acr_sku
  admin_enabled       = true
  tags                = var.tags
}

resource "azurerm_user_assigned_identity" "ingest" {
  name                = "drone-audio-ingest-id"
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = var.location
  tags                = var.tags
}

# Passwordless image pull. Requires Microsoft.Authorization/roleAssignments/
# write at the RG scope; toggle off (grant_acr_pull=false) and use admin creds
# if you lack User Access Administrator.
resource "azurerm_role_assignment" "ingest_acr_pull" {
  count                = var.grant_acr_pull ? 1 : 0
  scope                = azurerm_container_registry.acr.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.ingest.principal_id
}
