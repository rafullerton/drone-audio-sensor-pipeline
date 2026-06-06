output "redis_hostname" {
  value = azurerm_redis_cache.data.hostname
}

output "redis_ssl_port" {
  value = azurerm_redis_cache.data.ssl_port
}

output "redis_url" {
  description = "Full rediss:// URL with key — used by ingest/resampler/archiver/detector."
  value       = local.redis_url
  sensitive   = true
}

output "acr_login_server" {
  value = azurerm_container_registry.acr.login_server
}

output "ingest_fqdn" {
  description = "Public HTTPS host for the ingest. The phone's ingestUrl is https://<fqdn>/v1/bursts."
  value       = azurerm_container_app.ingest.ingress[0].fqdn
}

output "ingest_url" {
  value = "https://${azurerm_container_app.ingest.ingress[0].fqdn}/v1/bursts"
}

output "cosmos_endpoint" {
  description = "Cosmos DB endpoint for the validator (VALIDATOR_COSMOS_ENDPOINT)."
  value       = azurerm_cosmosdb_account.detections.endpoint
}

output "cosmos_database" {
  value = azurerm_cosmosdb_sql_database.main.name
}

output "cosmos_container" {
  value = azurerm_cosmosdb_sql_container.detections.name
}

output "admin_url" {
  description = "Admin dashboard URL."
  value       = "https://${azurerm_container_app.admin.ingress[0].fqdn}"
}

output "review_url" {
  description = "Review (QST analog) URL — live spectrogram + signatures + detection map."
  value       = "https://${azurerm_container_app.review.ingress[0].fqdn}"
}
