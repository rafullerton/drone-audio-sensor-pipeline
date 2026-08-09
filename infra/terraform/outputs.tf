output "resource_group_name" {
  value = data.azurerm_resource_group.rg.name
}

output "storage_account_name" {
  value = azurerm_storage_account.audio.name
}

output "blob_endpoint" {
  value = azurerm_storage_account.audio.primary_blob_endpoint
}

output "container_name" {
  value = azurerm_storage_container.audio.name
}

output "archiver_account_url" {
  description = "Set as ARCHIVER_BLOB_ACCOUNT_URL (with managed identity) or derive a connection string."
  value       = azurerm_storage_account.audio.primary_blob_endpoint
}

output "sim_prefix_path" {
  value = "${var.container_name}/${var.sim_prefix}"
}

output "prod_prefix_path" {
  value = "${var.container_name}/${var.prod_prefix}"
}
