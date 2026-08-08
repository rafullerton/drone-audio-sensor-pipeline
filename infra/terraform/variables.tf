variable "azure_environment" {
  description = "Azure cloud. usgovernment for Azure Government."
  type        = string
  default     = "usgovernment"
}

variable "subscription_id" {
  description = "Target subscription ID."
  type        = string
}

variable "resource_group_name" {
  description = "Existing resource group to deploy into (account is RG-scoped)."
  type        = string
  default     = "BattleLabAFTAC"
}

variable "location" {
  description = "Azure region."
  type        = string
  default     = "usgovvirginia"
}

variable "storage_account_name" {
  description = "Globally-unique storage account name (3-24 lowercase alphanumerics)."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]{3,24}$", var.storage_account_name))
    error_message = "storage_account_name must be 3-24 lowercase alphanumeric chars."
  }
}

variable "container_name" {
  description = "Blob container for audio archives."
  type        = string
  default     = "audio"
}

variable "sim_prefix" {
  description = "Blob prefix for simulator-origin audio (cheap, self-deleting lifecycle)."
  type        = string
  default     = "sim"
}

variable "prod_prefix" {
  description = "Blob prefix for real-device audio (Hot -> Cool -> Archive lifecycle)."
  type        = string
  default     = "prod"
}

variable "archiver_skip_origins" {
  description = "Comma-separated origins the archiver NEVER archives (acked + dropped). Set 'sim' so the 500-sensor load test doesn't churn the blob store; detection still runs."
  type        = string
  default     = "sim"
}

variable "manifest_prefix" {
  description = "Blob prefix for per-hour manifest JSON. Separate from audio so the archive lifecycle never tiers it — manifests stay online (Cool) for rehydration-free lookups."
  type        = string
  default     = "manifests"
}

variable "outbox_prefix" {
  description = "Blob prefix for the archiver's durable pre-ACK outbox. A live outbox blob lives only minutes (deleted the moment its hour flushes); this prefix's lifecycle rule is the backstop that reaps orphans a handoff/hard-crash left behind."
  type        = string
  default     = "outbox"
}

variable "outbox_delete_after_days" {
  description = "Delete outbox blobs this many days after last write. In-flight blobs are gone in minutes, so any blob older than this is an orphan (never compacted) — swept here. 1 = ~one daily pass past the flush horizon."
  type        = number
  default     = 1
}

variable "sim_cold_after_days" {
  description = "Days before simulator audio tiers to Cold. 0 = next lifecycle run."
  type        = number
  default     = 0
}

variable "sim_delete_after_days" {
  description = "Delete simulator audio this many days after creation. 2 = ~48h to prove costing."
  type        = number
  default     = 2
}

variable "prod_cool_after_days" {
  description = "Days before real-device audio tiers to Cool."
  type        = number
  default     = 1
}

variable "prod_archive_after_days" {
  description = "Days since LAST READ (last-access, not last-write) before real-device audio tiers to Archive. Data re-analyzed within this window stays online (Cool); requires last_access_time_enabled. >=30 respects Cool's minimum-retention floor (avoids early-deletion charges)."
  type        = number
  default     = 60
}

variable "prod_delete_after_days" {
  description = "Delete real-device audio after this many days. 0 disables deletion (keep indefinitely)."
  type        = number
  default     = 0
}

variable "tags" {
  description = "Resource tags."
  type        = map(string)
  default = {
    system  = "drone-sensor"
    managed = "terraform"
    plane   = "data-archive"
  }
}
