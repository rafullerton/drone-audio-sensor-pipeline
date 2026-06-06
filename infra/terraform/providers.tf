terraform {
  required_version = ">= 1.6"
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.0"
    }
  }
}

provider "azurerm" {
  features {}
  # Azure Government. Override via ARM_ENVIRONMENT / ARM_SUBSCRIPTION_ID env if
  # you prefer not to pin these in HCL.
  environment     = var.azure_environment
  subscription_id = var.subscription_id
}
