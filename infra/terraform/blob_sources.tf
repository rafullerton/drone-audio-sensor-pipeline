# Existing durable Blob/drop sources consumed by the Blob Finalizer.
#
# Source accounts and landing containers predate this Terraform stack and can
# carry irreplaceable accepted packets.  They are deliberately DATA references,
# not resources: enabling the finalizer must never make Terraform adopt, replace,
# or destroy an operator-created source account/container. The only managed
# source-scoped objects are an additive Event Grid subscription and, when
# explicitly adopted/imported, the account's singleton retention-only policy.

variable "blob_finalizer_sources" {
  description = "Existing Blob source aliases. generation_protection is an explicit active-mode attestation: versioning means account Blob versioning is enabled with no version-deletion policy; write_once means unique object names plus producer/RBAC controls prevent overwrite or deletion. Accounts/containers remain data references."
  type = map(object({
    account_name          = string
    resource_group_name   = optional(string, "")
    container_name        = string
    shadow_copy           = optional(bool, false)
    generation_protection = optional(string, "unverified")
  }))
  default = {}

  validation {
    condition = alltrue([
      for alias, source in var.blob_finalizer_sources :
      can(regex("^[a-z0-9][a-z0-9-]{0,48}$", alias)) &&
      can(regex("^[a-z0-9]{3,24}$", source.account_name)) &&
      can(regex("^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$", source.container_name)) &&
      !strcontains(source.container_name, "--") &&
      contains(["unverified", "versioning", "write_once"], source.generation_protection)
    ])
    error_message = "Blob source names must be Azure-safe and generation_protection must be unverified, versioning, or write_once."
  }
}

variable "blob_finalizer_source_allowlist" {
  description = "Trusted source aliases the finalizer may process. Empty by default; every enabled mode requires a non-empty subset of blob_finalizer_sources."
  type        = set(string)
  default     = []
}

variable "blob_finalizer_eventgrid_enabled" {
  description = "Create BlobCreated Event Grid subscriptions for allowlisted sources. Default false because Event Grid is not registered in the current Gov subscription; periodic source reconciliation is the safe trigger fallback."
  type        = bool
  default     = false
}

variable "blob_finalizer_managed_source_policy_aliases" {
  description = "Source aliases whose account-wide lifecycle policy Terraform adopts/owns. Default empty. Import an existing account policy before adding its alias; the managed policy contains retention-only rules and no age deletion."
  type        = set(string)
  default     = []
}

variable "blob_finalizer_external_source_deleters_disabled" {
  description = "Attest that non-lifecycle deleters outside this Terraform stack are disabled for every allowlisted external source. The managed gov receiver has a separate executable delete interlock."
  type        = bool
  default     = false
}

data "azurerm_storage_account" "blob_finalizer_source" {
  for_each = var.blob_finalizer_infrastructure_enabled ? var.blob_finalizer_sources : {}

  name                = each.value.account_name
  resource_group_name = each.value.resource_group_name != "" ? each.value.resource_group_name : data.azurerm_resource_group.rg.name
}

locals {
  blob_finalizer_source_config = {
    for alias, account in data.azurerm_storage_account.blob_finalizer_source : alias => {
      account_name          = account.name
      account_url           = account.primary_blob_endpoint
      container             = var.blob_finalizer_sources[alias].container_name
      resource_id           = account.id
      generation_protection = var.blob_finalizer_sources[alias].generation_protection
    }
  }
  # Limit account-key exposure to the aliases the enabled worker is permitted
  # to process. sensitive() prevents this JSON from appearing in normal plan or
  # output rendering; as with every Terraform-managed secret, remote state must
  # still be access-controlled and encrypted.
  blob_finalizer_source_connection_strings_json = sensitive(jsonencode({
    for alias, account in data.azurerm_storage_account.blob_finalizer_source :
    alias => account.primary_connection_string
    if local.blob_finalizer_account_key_auth &&
    local.blob_finalizer_mode_enabled &&
    contains(var.blob_finalizer_source_allowlist, alias)
  }))

  blob_finalizer_unknown_sources = setsubtract(
    var.blob_finalizer_source_allowlist,
    toset(keys(var.blob_finalizer_sources)),
  )

  blob_finalizer_unknown_managed_source_policy_aliases = setsubtract(
    var.blob_finalizer_managed_source_policy_aliases,
    toset(keys(var.blob_finalizer_sources)),
  )
  blob_finalizer_sources_without_managed_retention = setsubtract(
    var.blob_finalizer_source_allowlist,
    var.blob_finalizer_managed_source_policy_aliases,
  )
  blob_finalizer_known_gov_source_aliases = toset([
    for alias, source in var.blob_finalizer_sources : alias
    if source.account_name == "govinboundmchmr" && source.container_name == "inbound"
  ])
  blob_finalizer_external_source_allowlist = setsubtract(
    var.blob_finalizer_source_allowlist,
    local.blob_finalizer_known_gov_source_aliases,
  )
  blob_finalizer_shadow_copy_aliases = toset([
    for alias, source in var.blob_finalizer_sources : alias
    if source.shadow_copy
  ])
  blob_finalizer_shadow_sources_without_isolation = setsubtract(
    var.blob_finalizer_source_allowlist,
    local.blob_finalizer_shadow_copy_aliases,
  )
  blob_finalizer_allowlisted_known_gov_sources = setintersection(
    var.blob_finalizer_source_allowlist,
    local.blob_finalizer_known_gov_source_aliases,
  )
  blob_finalizer_active_sources_without_generation_protection = toset([
    for alias in var.blob_finalizer_source_allowlist : alias
    if try(var.blob_finalizer_sources[alias].generation_protection, "unverified") == "unverified"
  ])

  # A Storage account has one lifecycle management policy. Group aliases by
  # account so adopting an account with multiple landing containers still
  # produces exactly one Terraform resource and one retention-only rule per
  # container.
  blob_finalizer_managed_source_policy_accounts = {
    for alias, source in var.blob_finalizer_sources : source.account_name => {
      alias          = alias
      container_name = source.container_name
    }...
    if contains(var.blob_finalizer_managed_source_policy_aliases, alias)
  }
}

# Adoption is explicit and default-off because a Storage account lifecycle
# policy is a singleton. If a policy already exists, import it at the keyed
# address before enabling this alias. Terraform then replaces all age-delete
# rules with these retention-only rules. The policy may cool source ZIPs, but it
# never archives or deletes a source based on age.
resource "azurerm_storage_management_policy" "blob_finalizer_source" {
  for_each = var.blob_finalizer_infrastructure_enabled ? local.blob_finalizer_managed_source_policy_accounts : {}

  storage_account_id = data.azurerm_storage_account.blob_finalizer_source[each.value[0].alias].id

  dynamic "rule" {
    for_each = { for source in each.value : source.alias => source }

    content {
      name    = "retain-${rule.key}"
      enabled = true

      filters {
        prefix_match = ["${rule.value.container_name}/"]
        blob_types   = ["blockBlob"]
      }

      actions {
        base_blob {
          tier_to_cool_after_days_since_modification_greater_than = 30
          # Deliberately no Archive or delete action. Completion-proven worker
          # cleanup is the only path that may remove a landing copy.
        }
      }
    }
  }

  lifecycle {
    prevent_destroy = true

    precondition {
      condition     = length(local.blob_finalizer_unknown_managed_source_policy_aliases) == 0
      error_message = "Managed source policy aliases must exist in blob_finalizer_sources."
    }
  }
}

# One durable object-created event per allowlisted source. Duplicate delivery is
# expected and safe: immutable source identity plus the Cosmos ledger de-duplicate
# work. Disabling the worker removes only this trigger; it never removes a source
# object or a queued message.
resource "azurerm_eventgrid_event_subscription" "blob_finalizer_source" {
  for_each = var.blob_finalizer_infrastructure_enabled && var.blob_finalizer_eventgrid_enabled && var.blob_finalizer_mode != "disabled" ? {
    for alias, source in var.blob_finalizer_sources : alias => source
    if contains(var.blob_finalizer_source_allowlist, alias)
  } : {}

  name  = "blob-finalizer-${each.key}"
  scope = data.azurerm_storage_account.blob_finalizer_source[each.key].id

  included_event_types  = ["Microsoft.Storage.BlobCreated"]
  event_delivery_schema = "EventGridSchema"

  subject_filter {
    subject_begins_with = "/blobServices/default/containers/${each.value.container_name}/blobs/"
    subject_ends_with   = ".zip"
    case_sensitive      = false
  }

  storage_queue_endpoint {
    storage_account_id                    = azurerm_storage_account.blob_finalizer_queue[0].id
    queue_name                            = azurerm_storage_queue.blob_finalizer_live_jobs[0].name
    queue_message_time_to_live_in_seconds = -1
  }

  retry_policy {
    event_time_to_live    = 1440
    max_delivery_attempts = 30
  }

  depends_on = [
    azurerm_container_app.blob_finalizer,
    # Live-gov consumer drain is deliberately staged and verified separately.
    # An external-source subscription must not acquire unrelated app updates.
    azurerm_storage_management_policy.blob_finalizer_source,
    azurerm_storage_queue.blob_finalizer_live_jobs,
  ]

  lifecycle {
    precondition {
      condition     = local.blob_finalizer_mode_configuration_valid
      error_message = "Blob source triggers require a fully gated shadow/active finalizer configuration."
    }
  }
}
