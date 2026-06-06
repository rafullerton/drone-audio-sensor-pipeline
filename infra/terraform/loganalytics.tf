# Log Analytics workspace — required backing store for the Container Apps
# environment (logs + metrics for the ingest service).
#
# Stays in var.location (usgovvirginia) even when compute moved to usgovtexas:
# a Container Apps environment can reference a LAW in another region, and the
# workspace was already created here — pinning it avoids a name-collision
# force-replace (409: name still reserved in the old region).

resource "azurerm_log_analytics_workspace" "law" {
  name                = "drone-audio-law"
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = var.location
  sku                 = "PerGB2018"
  retention_in_days   = var.log_analytics_retention_days
  tags                = var.tags
}
