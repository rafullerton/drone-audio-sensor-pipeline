# Cosmos DB — the detections store (Firestore parity).
#
# GCP mirrored each detection to Firestore detections/{id} with a TTL so the
# admin could cheaply query "recent detections". Cosmos serverless is the
# Azure-native equivalent with built-in TTL: the container's default_ttl expires
# detection docs automatically (1 h by default), so the store stays small and
# cheap without a cleanup job. The validator writes here (passwordless, via its
# managed identity) in addition to the Redis detections stream.

resource "azurerm_cosmosdb_account" "detections" {
  name                = var.cosmos_account_name
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = var.location
  offer_type          = "Standard"
  kind                = "GlobalDocumentDB"

  consistency_policy {
    consistency_level = "Session"
  }
  geo_location {
    location          = var.location
    failover_priority = 0
  }
  capabilities {
    name = "EnableServerless"
  }

  tags = var.tags
}

resource "azurerm_cosmosdb_sql_database" "main" {
  name                = "drone"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
}

resource "azurerm_cosmosdb_sql_container" "detections" {
  name                = "detections"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/device_id"]
  # Container default = the prod retention (30 days). The validator writes a
  # per-doc `ttl` per origin, so simulator detections override this to a short
  # expiry while real-device detections fall back to the 30-day default.
  default_ttl = var.cosmos_prod_ttl_seconds
}

# Data-plane RBAC (Cosmos-specific, account-scoped — no subscription-level role
# rights needed): grant the validator's managed identity the built-in Cosmos DB
# Data Contributor role so it can write detections without an account key.
resource "azurerm_cosmosdb_sql_role_assignment" "validator_writer" {
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  role_definition_id  = "${azurerm_cosmosdb_account.detections.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002"
  principal_id        = azurerm_user_assigned_identity.ingest.principal_id
  scope               = azurerm_cosmosdb_account.detections.id
}
