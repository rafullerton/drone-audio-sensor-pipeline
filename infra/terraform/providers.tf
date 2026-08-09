terraform {
  required_version = ">= 1.6"
  required_providers {
    azurerm = {
      source = "hashicorp/azurerm"
      # Pinned: azurerm >= 4.74 calls the storage API at 2025-08-01, which Azure
      # Government doesn't support yet (Gov tops out at 2025-06-01). 4.60 uses a
      # Gov-supported storage API and has every feature we use.
      version = "4.60.0"
    }
    random = {
      source  = "hashicorp/random"
      version = ">= 3.5"
    }
  }
}

provider "azurerm" {
  features {
    storage {
      # All containers in this root use ARM IDs and no account config uses
      # queue_properties or static_website, so suppress AzureRM's legacy
      # provider-side data-plane probe. Account-key runtime secrets are read
      # from ARM and injected into Container Apps independently of this switch.
      data_plane_available = false
    }
  }
  # Azure Government. Override via ARM_ENVIRONMENT / ARM_SUBSCRIPTION_ID env if
  # you prefer not to pin these in HCL.
  environment     = var.azure_environment
  subscription_id = var.subscription_id
  # RG-scoped accounts can't register providers at the subscription scope. The
  # providers we use are already registered, so skip auto-registration.
  resource_provider_registrations = "none"
}
