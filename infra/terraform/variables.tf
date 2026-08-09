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
  default     = "sim,gov-noarchive"
}

variable "archiver_extra_streams" {
  description = "Comma-separated additional Redis streams archived verbatim by the primary archiver. Mirrors its live hold-ring routing; OWA has a separate archiver app."
  type        = string
  default     = "audio_bursts_hold"
}

variable "archiver_segments_stream" {
  description = "Pre-vetted segment Redis stream archived verbatim by the primary archiver."
  type        = string
  default     = "audio_segments"
}

variable "archiver_redis_batch_count" {
  description = "Maximum Redis entries delivered to either archiver per read. Must remain strictly below every archiver Finalizer headroom pending ceiling."
  type        = number
  default     = 64

  validation {
    condition     = var.archiver_redis_batch_count > 0 && floor(var.archiver_redis_batch_count) == var.archiver_redis_batch_count
    error_message = "archiver_redis_batch_count must be a positive integer."
  }
}

variable "archiver_owa_image" {
  description = "OWA archiver image. Empty uses archiver_image, then the placeholder; image rollouts remain out-of-band."
  type        = string
  default     = ""
}

variable "archiver_owa_window_seconds" {
  description = "OWA device-hour bucket window (mirrors the live 15-minute setting)."
  type        = number
  default     = 900

  validation {
    condition     = contains([900, 3600], var.archiver_owa_window_seconds)
    error_message = "archiver_owa_window_seconds must be 900 or 3600 seconds."
  }
}

variable "archiver_owa_pre_cutover_window_seconds" {
  description = "Historical OWA partition width before the UTC cutover; 3600 preserves the existing hourly key family."
  type        = number
  default     = 3600

  validation {
    condition     = contains([0, 900, 3600], var.archiver_owa_pre_cutover_window_seconds)
    error_message = "archiver_owa_pre_cutover_window_seconds must be 0, 900, or 3600 seconds."
  }
}

variable "archiver_owa_partition_cutover_ms" {
  description = "UTC-hour-aligned epoch-millisecond boundary between historical and current OWA partition layouts."
  type        = number
  default     = 1786096800000

  validation {
    condition = (
      var.archiver_owa_partition_cutover_ms >= 0 &&
      floor(var.archiver_owa_partition_cutover_ms) == var.archiver_owa_partition_cutover_ms &&
      var.archiver_owa_partition_cutover_ms % 3600000 == 0
    )
    error_message = "archiver_owa_partition_cutover_ms must be zero or a non-negative UTC-hour-aligned epoch millisecond value."
  }
}

variable "archiver_owa_max_open_seconds" {
  description = "Maximum OWA bucket age before flush (mirrors the live 20-minute setting)."
  type        = number
  default     = 1200
}

variable "manifest_prefix" {
  description = "Blob prefix for per-hour manifest JSON. Separate from audio so the archive lifecycle never tiers it — manifests stay online (Cool) for rehydration-free lookups."
  type        = string
  default     = "manifests"
}

variable "outbox_prefix" {
  description = "Default durable pre-ACK outbox prefix (used by the separately deployed OWA archiver). Lifecycle never time-deletes it."
  type        = string
  default     = "outbox"
}

variable "archiver_outbox_prefix" {
  description = "Durable pre-ACK outbox prefix for the Terraform-managed primary/quad archiver. Kept distinct from the OWA archiver because Redis message ids are stream-local."
  type        = string
  default     = "outbox-quad"
}

variable "outbox_cool_after_days" {
  description = "Days before a stranded outbox blob moves to Cool. Outbox blobs are never lifecycle-deleted because age alone cannot prove the hourly archive committed."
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
