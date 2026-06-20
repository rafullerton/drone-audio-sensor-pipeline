# IoT Hub (+ DPS) — the management plane for phones, the simulator fleet, and
# the Shaw bridge sensors. Not AKS-backed, so it provisions independently of the
# Container Apps capacity blocker.
#
# Devices register here (ARGOS-SHAW-* via shaw_bridge/register_sensors,
# DRONE-SENSOR-* via the sim, PHONE-* via the app); SoH telemetry lands here and
# C2D commands (wipe/set_state/reboot) go out. DPS gives the phones a zero-touch
# provisioning id scope.

resource "azurerm_iothub" "main" {
  name                = var.iothub_name
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = var.location
  # Match the deployed hub (Gov default) so a future apply doesn't try to
  # null it out — which force-replaces the hub and wipes registered devices.
  min_tls_version = "1.2"

  sku {
    name     = var.iothub_sku
    capacity = var.iothub_capacity
  }

  tags = var.tags
}

resource "azurerm_iothub_dps" "main" {
  count               = var.enable_dps ? 1 : 0
  name                = "${var.iothub_name}-dps"
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = var.location

  sku {
    name     = "S1"
    capacity = 1
  }

  linked_hub {
    location          = var.location
    connection_string = "HostName=${azurerm_iothub.main.hostname};SharedAccessKeyName=${azurerm_iothub.main.shared_access_policy[0].key_name};SharedAccessKey=${azurerm_iothub.main.shared_access_policy[0].primary_key}"
  }

  tags = var.tags
}

variable "iothub_name" {
  description = "IoT Hub name (globally unique)."
  type        = string
  default     = "drone-audio-hub-mchmr"
}

variable "iothub_sku" {
  description = "IoT Hub SKU. F1 = free (1 per sub, 8k msgs/day); S1 = standard (~400k/day/unit)."
  type        = string
  default     = "S1"
}

variable "iothub_capacity" {
  description = "IoT Hub units. 300 sensors @ 60s SoH ~= 432k msgs/day ~= 2 S1 units."
  type        = number
  default     = 1
}

variable "enable_dps" {
  description = "Provision a Device Provisioning Service linked to the hub (zero-touch phone enrollment). Off: phones provision via baked IoT Hub connection strings, so DPS is unused (its symmetric-key path 401s anyway)."
  type        = bool
  default     = false
}

output "iothub_name" {
  value = azurerm_iothub.main.name
}

output "iothub_hostname" {
  value = azurerm_iothub.main.hostname
}

output "dps_id_scope" {
  description = "DPS id scope for phone provisioning (phone build -PdpsIdScope)."
  value       = var.enable_dps ? azurerm_iothub_dps.main[0].id_scope : ""
}

output "dps_global_endpoint" {
  value = var.enable_dps ? "global.azure-devices-provisioning.us" : ""
}
