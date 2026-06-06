# Log Analytics workspace — required backing store for the Container Apps
# environment (logs + metrics for the ingest service).

resource "azurerm_log_analytics_workspace" "law" {
  name                = "drone-audio-law"
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = local.compute_location
  sku                 = "PerGB2018"
  retention_in_days   = var.log_analytics_retention_days
  tags                = var.tags
}
