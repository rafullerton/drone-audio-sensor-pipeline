# Durable Blob-source finalization plane.
#
# This plane is additive and disabled by default. It never owns a landing
# account/container. Its own stateful resources are protected from destroy, raw
# recovery deletion is hard-disabled, and no age-based management policy is
# attached to pending, quarantine, or recovery data. The separate delete-hold
# container is the sole exception: it keeps a verified source-delete safety copy
# online for a bounded period after landing cleanup.

locals {
  blob_finalizer_image = var.blob_finalizer_image != "" ? var.blob_finalizer_image : var.worker_placeholder_image

  blob_finalizer_account_key_auth = var.blob_finalizer_storage_auth_mode == "account_key"
  blob_finalizer_managed_identity_auth = (
    var.blob_finalizer_storage_auth_mode == "managed_identity"
  )
  # Account-key mode deliberately avoids Microsoft.Authorization role writes.
  # The finalizer identity remains attached for Cosmos DB only.
  blob_finalizer_acr_admin_auth = (
    local.blob_finalizer_account_key_auth || !var.blob_finalizer_grant_acr_pull
  )
  blob_finalizer_shadow_uses_source_account = (
    var.blob_finalizer_shadow_account_source_alias != ""
  )
  blob_finalizer_shadow_account_source_valid = try(
    contains(
      var.blob_finalizer_source_allowlist,
      var.blob_finalizer_shadow_account_source_alias,
    ) &&
    var.blob_finalizer_sources[var.blob_finalizer_shadow_account_source_alias].shadow_copy &&
    var.blob_finalizer_sources[var.blob_finalizer_shadow_account_source_alias].account_name != azurerm_storage_account.audio.name,
    false,
  )
  # Shadow account-key deployments publish only into their isolated source
  # account. The production archive key is selected only for active mode.
  blob_finalizer_archive_connection_string = sensitive(
    local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_shadow && local.blob_finalizer_shadow_uses_source_account ?
    try(
      data.azurerm_storage_account.blob_finalizer_source[var.blob_finalizer_shadow_account_source_alias].primary_connection_string,
      "",
    ) :
    azurerm_storage_account.audio.primary_connection_string
  )
  blob_finalizer_archive_account_url = (
    local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_shadow && local.blob_finalizer_shadow_uses_source_account ?
    try(
      data.azurerm_storage_account.blob_finalizer_source[var.blob_finalizer_shadow_account_source_alias].primary_blob_endpoint,
      "",
    ) :
    azurerm_storage_account.audio.primary_blob_endpoint
  )

  blob_finalizer_source_allowlist_json = jsonencode(sort(tolist(var.blob_finalizer_source_allowlist)))
  blob_finalizer_source_config_json    = jsonencode(local.blob_finalizer_source_config)
  blob_finalizer_redis_headroom_rules_json = jsonencode(
    var.blob_finalizer_redis_headroom_rules
  )
  blob_finalizer_required_admission_streams = toset([
    "audio_bursts",
    "audio_bursts_owa",
    "audio_bursts_hold",
  ])
  blob_finalizer_configured_admission_streams = toset([
    for rule in var.blob_finalizer_redis_headroom_rules : rule.admission_stream
  ])
  # These identities mirror the deployed live topology. OWA's retired
  # `owa`/`poe` prototype groups are deliberately excluded: the production
  # path is raw archiving + Navi assembler -> Navi windows -> detections.
  # Keeping the set executable prevents a superficially valid rule per ring
  # from omitting the actual detector/voice/candidate/validator dependency.
  blob_finalizer_required_headroom_identities = toset(concat([
    jsonencode(["audio_bursts", "audio_bursts", "detector"]),
    jsonencode(["audio_bursts", "audio_bursts", "ast"]),
    jsonencode(["audio_bursts", "detection_candidates", "validator"]),
    jsonencode(["audio_bursts", "detections", "tak-publisher"]),
    jsonencode(["audio_bursts_owa", "audio_bursts_owa", "archiver"]),
    jsonencode(["audio_bursts_owa", "audio_bursts_owa", "navi-assembler"]),
    jsonencode(["audio_bursts_owa", "navi_windows", "navi"]),
    jsonencode(["audio_bursts_owa", "detections", "tak-publisher"]),
    jsonencode(["audio_bursts_hold", "audio_bursts_hold", "archiver"]),
    ], var.enable_specter ? [
    jsonencode(["audio_bursts", "audio_bursts", "detector-16k"]),
    jsonencode(["audio_bursts", "detection_candidates_16k", "validator-specter"]),
  ] : []))
  blob_finalizer_configured_headroom_identities = toset([
    for rule in var.blob_finalizer_redis_headroom_rules : jsonencode([
      rule.admission_stream,
      rule.stream,
      rule.group,
    ])
  ])
  blob_finalizer_missing_headroom_identities = setsubtract(
    local.blob_finalizer_required_headroom_identities,
    local.blob_finalizer_configured_headroom_identities,
  )
  blob_finalizer_missing_admission_headroom = setsubtract(
    local.blob_finalizer_required_admission_streams,
    local.blob_finalizer_configured_admission_streams,
  )
  blob_finalizer_redis_headroom_valid = (
    length(var.blob_finalizer_redis_headroom_rules) > 0 &&
    length(local.blob_finalizer_missing_admission_headroom) == 0 &&
    length(local.blob_finalizer_missing_headroom_identities) == 0
  )
  archiver_redis_batch_headroom_safe = alltrue([
    for rule in var.blob_finalizer_redis_headroom_rules :
    var.archiver_redis_batch_count < rule.max_pending
    if rule.group == "archiver"
  ])

  archiver_blob_source_allowlist_json = jsonencode(sort(tolist(var.archiver_blob_source_allowlist)))
  archiver_blob_source_allowlist_not_finalized = setsubtract(
    var.archiver_blob_source_allowlist,
    var.blob_finalizer_source_allowlist,
  )

  blob_finalizer_mode_enabled = var.blob_finalizer_mode != "disabled"
  blob_finalizer_mode_shadow  = var.blob_finalizer_mode == "shadow"
  blob_finalizer_mode_active  = var.blob_finalizer_mode == "active"
  blob_finalizer_active_known_gov_cutover = (
    local.blob_finalizer_mode_active &&
    length(local.blob_finalizer_allowlisted_known_gov_sources) > 0
  )
  blob_finalizer_shadow_sources_valid = (
    !local.blob_finalizer_mode_shadow || (
      length(local.blob_finalizer_allowlisted_known_gov_sources) == 0 &&
      length(local.blob_finalizer_shadow_sources_without_isolation) == 0
    )
  )

  # This pause is a separate staged switch: first deploy the compatible image,
  # import/manage the legacy worker, and stop both consumers; only after their
  # revisions drain may active finalization use the live government source.
  gov_receiver_blob_consume_enabled = !var.gov_blob_consumption_paused
  gov_receiver_source_delete_enabled = (
    var.gov_source_delete_enabled && !var.gov_blob_consumption_paused
  )
  gov_receiver_image_pinned = can(regex(
    "@sha256:[0-9a-f]{64}$",
    var.gov_receiver_image,
  ))
  gov_receiver_image_approved = contains(
    var.gov_receiver_blob_consume_gate_approved_images,
    var.gov_receiver_image,
  )
  blob_finalizer_known_gov_cutover_valid = (
    !local.blob_finalizer_active_known_gov_cutover || (
      var.gov_blob_consumption_paused &&
      var.gov_worker_management_enabled &&
      local.gov_receiver_image_pinned &&
      local.gov_receiver_image_approved
    )
  )
  blob_finalizer_image_pinned = can(regex("@sha256:[0-9a-f]{64}$", var.blob_finalizer_image))
  blob_finalizer_queue_lease_valid = (
    var.blob_finalizer_queue_renew_seconds < var.blob_finalizer_queue_visibility_seconds / 2
  )
  blob_finalizer_reconcile_bounds_valid = (
    var.blob_finalizer_reconcile_max_jobs_per_pass <= var.blob_finalizer_reconcile_max_blobs_per_pass &&
    var.blob_finalizer_reconcile_retry_after_seconds > var.blob_finalizer_reconcile_claim_ttl_seconds
  )
  blob_finalizer_archive_partition_policy_valid = (
    (!local.blob_finalizer_mode_enabled || contains(
      [900, 3600],
      var.blob_finalizer_archive_hole_window_seconds,
    )) &&
    (!local.blob_finalizer_mode_enabled || contains(
      [900, 3600],
      var.blob_finalizer_archive_non_owa_hole_window_seconds,
    )) &&
    (
      var.blob_finalizer_archive_partition_cutover_ms == 0 ?
      var.blob_finalizer_archive_post_cutover_window_seconds == 0 :
      contains(
        [900, 3600],
        var.blob_finalizer_archive_post_cutover_window_seconds,
      )
    )
  )

  blob_finalizer_mode_configuration_valid = (
    !local.blob_finalizer_mode_enabled || (
      var.blob_finalizer_infrastructure_enabled &&
      var.blob_finalizer_reconcile_enabled &&
      local.blob_finalizer_reconcile_bounds_valid &&
      local.blob_finalizer_archive_partition_policy_valid &&
      local.blob_finalizer_image_pinned &&
      local.blob_finalizer_shadow_sources_valid &&
      local.blob_finalizer_known_gov_cutover_valid &&
      (
        length(local.blob_finalizer_external_source_allowlist) == 0 ||
        var.blob_finalizer_external_source_deleters_disabled
      ) &&
      length(var.blob_finalizer_source_allowlist) > 0 &&
      length(local.blob_finalizer_unknown_sources) == 0 &&
      length(local.blob_finalizer_unknown_managed_source_policy_aliases) == 0 &&
      length(local.blob_finalizer_sources_without_managed_retention) == 0 &&
      (!local.blob_finalizer_mode_active || (
        var.blob_finalizer_cutover_approved &&
        length(local.blob_finalizer_active_sources_without_generation_protection) == 0 &&
        local.blob_finalizer_redis_headroom_valid
      ))
    )
  )
  archiver_blob_source_skip_safe = (
    !var.archiver_blob_source_skip_enabled || (
      local.blob_finalizer_mode_active &&
      var.blob_finalizer_cutover_approved &&
      length(var.archiver_blob_source_allowlist) > 0 &&
      length(local.archiver_blob_source_allowlist_not_finalized) == 0
    )
  )
}

variable "archiver_blob_source_skip_enabled" {
  description = "Permit stream archivers to ACK proven blob_source entries without an outbox. False preserves universal stream archival and is the safe default."
  type        = bool
  default     = false
}

variable "archiver_blob_source_allowlist" {
  description = "Trusted source aliases eligible for blob_source ACK/skip after finalizer cutover. Must be a non-empty subset of the active finalizer allowlist when skip is enabled."
  type        = set(string)
  default     = []
}

variable "blob_finalizer_infrastructure_enabled" {
  description = "Create/adopt the finalizer-owned recovery, queue, ledger, identity, and Container App resources. False is the safe repository default."
  type        = bool
  default     = false
}

variable "blob_finalizer_mode" {
  description = "Worker mode: disabled (no replicas/triggers), shadow (retain landing and keep universal stream archival), or active (requires explicit cutover approval)."
  type        = string
  default     = "disabled"

  validation {
    condition     = contains(["disabled", "shadow", "active"], var.blob_finalizer_mode)
    error_message = "blob_finalizer_mode must be disabled, shadow, or active."
  }
}

variable "blob_finalizer_cutover_approved" {
  description = "Explicit safety interlock for active mode, landing deletion, or Redis archiver blob-source skips. Leave false until shadow parity and rollback evidence are reviewed."
  type        = bool
  default     = false
}

variable "blob_finalizer_archive_hole_window_seconds" {
  description = "Operator-attested OWA canonical partition width before any cutover for clock hours with no audio_catalog evidence. Enabled finalizers require 900 or 3600; zero is allowed only while disabled."
  type        = number
  default     = 0

  validation {
    condition     = contains([0, 900, 3600], var.blob_finalizer_archive_hole_window_seconds)
    error_message = "blob_finalizer_archive_hole_window_seconds must be 0, 900, or 3600 seconds."
  }
}

variable "blob_finalizer_archive_non_owa_hole_window_seconds" {
  description = "Operator-attested canonical partition width for quad/hold clock hours with no audio_catalog evidence. This is independent of the OWA cutover; enabled finalizers require 900 or 3600."
  type        = number
  default     = 0

  validation {
    condition     = contains([0, 900, 3600], var.blob_finalizer_archive_non_owa_hole_window_seconds)
    error_message = "blob_finalizer_archive_non_owa_hole_window_seconds must be 0, 900, or 3600 seconds."
  }
}

variable "blob_finalizer_archive_partition_cutover_ms" {
  description = "Optional UTC-hour-aligned epoch-millisecond boundary after which pure catalog holes use the post-cutover partition width. Zero disables the cutover."
  type        = number
  default     = 0

  validation {
    condition = (
      var.blob_finalizer_archive_partition_cutover_ms >= 0 &&
      floor(var.blob_finalizer_archive_partition_cutover_ms) == var.blob_finalizer_archive_partition_cutover_ms &&
      var.blob_finalizer_archive_partition_cutover_ms % 3600000 == 0
    )
    error_message = "blob_finalizer_archive_partition_cutover_ms must be zero or a non-negative UTC-hour-aligned epoch millisecond value."
  }
}

variable "blob_finalizer_archive_post_cutover_window_seconds" {
  description = "Canonical partition width for pure catalog holes at or after the configured cutover. Must be zero without a cutover, or 900/3600 with one."
  type        = number
  default     = 0

  validation {
    condition     = contains([0, 900, 3600], var.blob_finalizer_archive_post_cutover_window_seconds)
    error_message = "blob_finalizer_archive_post_cutover_window_seconds must be 0, 900, or 3600 seconds."
  }
}

variable "blob_finalizer_image" {
  description = "Blob Finalizer image. Empty uses the non-consuming worker placeholder only in disabled mode; shadow/active require an immutable @sha256 digest and Terraform owns it."
  type        = string
  default     = ""
}

variable "blob_finalizer_storage_auth_mode" {
  description = "Blob Finalizer Blob/Queue and ACR authentication mode. managed_identity preserves the RBAC deployment; account_key injects sensitive storage connection strings and ACR admin credentials without creating Blob/Queue/ACR ARM role assignments. Cosmos DB continues to use the dedicated managed identity."
  type        = string
  default     = "managed_identity"

  validation {
    condition     = contains(["managed_identity", "account_key"], var.blob_finalizer_storage_auth_mode)
    error_message = "blob_finalizer_storage_auth_mode must be managed_identity or account_key."
  }
}

variable "blob_finalizer_grant_acr_pull" {
  description = "Grant AcrPull to the dedicated finalizer identity in managed_identity mode. Account-key mode always uses ACR admin credentials and ignores this switch."
  type        = bool
  default     = true
}

variable "blob_finalizer_recovery_account_name" {
  description = "Dedicated full-fidelity recovery/quarantine storage account. Import an existing account before enabling infrastructure; never reuse the canonical archive account."
  type        = string
  default     = "dronefinalizerrawmchmr"

  validation {
    condition     = can(regex("^[a-z0-9]{3,24}$", var.blob_finalizer_recovery_account_name))
    error_message = "blob_finalizer_recovery_account_name must be 3-24 lowercase alphanumeric characters."
  }
}

variable "blob_finalizer_queue_account_name" {
  description = "Dedicated queue-only storage account. Its key is exposed to the Container Apps scaler and, in account_key mode, the finalizer worker; it cannot read source, recovery, or canonical audio."
  type        = string
  default     = "dronefinalizerqmchmr"

  validation {
    condition     = can(regex("^[a-z0-9]{3,24}$", var.blob_finalizer_queue_account_name))
    error_message = "blob_finalizer_queue_account_name must be 3-24 lowercase alphanumeric characters."
  }
}

variable "blob_finalizer_recovery_container_name" {
  description = "Restricted, full-fidelity raw ZIP recovery container. No lifecycle deletion is configured."
  type        = string
  default     = "raw-recovery"

  validation {
    condition     = can(regex("^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$", var.blob_finalizer_recovery_container_name)) && !strcontains(var.blob_finalizer_recovery_container_name, "--")
    error_message = "blob_finalizer_recovery_container_name must be a valid 3-63 character Azure container name."
  }
}

variable "blob_finalizer_delete_hold_container_name" {
  description = "Restricted temporary safety-copy container used immediately before a completion-proven landing delete. Its blobs, prior versions, and snapshots alone receive the bounded delete-hold lifecycle."
  type        = string
  default     = "raw-delete-hold"

  validation {
    condition     = can(regex("^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$", var.blob_finalizer_delete_hold_container_name)) && !strcontains(var.blob_finalizer_delete_hold_container_name, "--")
    error_message = "blob_finalizer_delete_hold_container_name must be a valid 3-63 character Azure container name."
  }
}

variable "blob_finalizer_delete_hold_after_days" {
  description = "Whole days (minimum one week) before Azure lifecycle removes blobs, prior versions, and snapshots from the temporary source-delete safety container. Raw recovery and quarantine are excluded by container prefix."
  type        = number
  default     = 7

  validation {
    condition     = var.blob_finalizer_delete_hold_after_days >= 7 && var.blob_finalizer_delete_hold_after_days <= 365 && floor(var.blob_finalizer_delete_hold_after_days) == var.blob_finalizer_delete_hold_after_days
    error_message = "blob_finalizer_delete_hold_after_days must be a whole number from 7 through 365."
  }
}

variable "blob_finalizer_quarantine_container_name" {
  description = "Restricted malformed/unknown-source quarantine container. No lifecycle deletion is configured."
  type        = string
  default     = "quarantine"

  validation {
    condition     = can(regex("^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$", var.blob_finalizer_quarantine_container_name)) && !strcontains(var.blob_finalizer_quarantine_container_name, "--")
    error_message = "blob_finalizer_quarantine_container_name must be a valid 3-63 character Azure container name."
  }
}

variable "blob_finalizer_shadow_container_name" {
  description = "Protected publication target used by shadow mode. It is isolated from the canonical audio container and has no lifecycle policy."
  type        = string
  default     = "audio-shadow"

  validation {
    condition     = can(regex("^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$", var.blob_finalizer_shadow_container_name)) && !strcontains(var.blob_finalizer_shadow_container_name, "--")
    error_message = "blob_finalizer_shadow_container_name must be a valid 3-63 character Azure container name."
  }
}

variable "blob_finalizer_shadow_account_source_alias" {
  description = "Optional source alias whose isolated storage account owns the protected shadow container. Required for account_key shadow mode so the production archive account key is never injected into a shadow revision. Keep the alias configured after cutover to avoid relocating a prevent_destroy container."
  type        = string
  default     = ""

  validation {
    condition     = var.blob_finalizer_shadow_account_source_alias == "" || can(regex("^[a-z0-9][a-z0-9-]{0,48}$", var.blob_finalizer_shadow_account_source_alias))
    error_message = "blob_finalizer_shadow_account_source_alias must be empty or a valid declared source alias."
  }
}

variable "blob_finalizer_queue_name" {
  description = "Durable Event Grid/object-job queue consumed by the Blob Finalizer."
  type        = string
  default     = "blob-finalizer-jobs"

  validation {
    condition     = can(regex("^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$", var.blob_finalizer_queue_name)) && !strcontains(var.blob_finalizer_queue_name, "--")
    error_message = "blob_finalizer_queue_name must be a valid 3-63 character Azure queue name."
  }
}

variable "blob_finalizer_live_queue_name" {
  description = "Dedicated priority queue populated by the live Blob change-feed dispatcher."
  type        = string
  default     = "blob-finalizer-live-jobs"

  validation {
    condition     = can(regex("^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$", var.blob_finalizer_live_queue_name)) && !strcontains(var.blob_finalizer_live_queue_name, "--") && var.blob_finalizer_live_queue_name != var.blob_finalizer_queue_name
    error_message = "blob_finalizer_live_queue_name must be a valid, distinct 3-63 character Azure queue name."
  }
}

variable "blob_finalizer_live_demotion_enabled" {
  description = "Move Change Feed jobs that have aged beyond the live window to the archival queue using send-before-ACK handoff semantics. Keep false until the source upload-after-capture contract is verified."
  type        = bool
  default     = false
}

variable "blob_finalizer_ledger_container_name" {
  description = "Cosmos source-processing ledger container, partitioned by /source_key and retained indefinitely."
  type        = string
  default     = "blob_source_ledger"
}

variable "blob_finalizer_delete_landing_enabled" {
  description = "Allow deletion of a prior landing copy only after current canonical Blob/Cosmos/SOH coverage plus recovery and temporary delete-hold proofs. False retains both copies and is the safe migration default."
  type        = bool
  default     = false
}

variable "blob_finalizer_delete_source_allowlist" {
  description = "Exact immutable source ledger keys selected for proof-gated cleanup. Use one key for canary; the literal '*' alone explicitly selects the fully verified backlog. Mutable Blob names are not accepted by the worker."
  type        = set(string)
  default     = []

  validation {
    condition = (
      alltrue([for value in var.blob_finalizer_delete_source_allowlist : trimspace(value) != ""]) &&
      (!contains(var.blob_finalizer_delete_source_allowlist, "*") || length(var.blob_finalizer_delete_source_allowlist) == 1)
    )
    error_message = "blob_finalizer_delete_source_allowlist must contain nonempty exact values, or the literal '*' by itself."
  }
}

variable "blob_finalizer_archive_recovery_enabled" {
  description = "Allow the worker to tier a verified recovery ZIP to Azure Archive after complete canonical publication. False keeps recovery operationally online during migration."
  type        = bool
  default     = false
}

variable "blob_finalizer_cpu" {
  description = "vCPU per Blob Finalizer replica."
  type        = number
  default     = 2
}

variable "blob_finalizer_memory" {
  description = "Memory per Blob Finalizer replica; decode code must remain bounded independently of this limit."
  type        = string
  default     = "4Gi"
}

variable "blob_finalizer_max_replicas" {
  description = "Hard concurrency ceiling for source finalization. Source leases and hourly Blob leases remain required even when this is one."
  type        = number
  default     = 1

  validation {
    condition     = var.blob_finalizer_max_replicas >= 1 && var.blob_finalizer_max_replicas <= 36 && floor(var.blob_finalizer_max_replicas) == var.blob_finalizer_max_replicas
    error_message = "blob_finalizer_max_replicas must be between 1 and 36."
  }
}

variable "blob_finalizer_min_replicas" {
  description = "Warm finalizer replica floor during sustained live ingestion and backlog recovery."
  type        = number
  default     = 1

  validation {
    condition     = var.blob_finalizer_min_replicas >= 1 && var.blob_finalizer_min_replicas <= 24 && floor(var.blob_finalizer_min_replicas) == var.blob_finalizer_min_replicas
    error_message = "blob_finalizer_min_replicas must be between 1 and 24."
  }
}

variable "blob_finalizer_redis_rate_per_second" {
  description = "Global Blob-derived live-event admission rate shared by all finalizer replicas."
  type        = number
  default     = 25

  validation {
    condition     = var.blob_finalizer_redis_rate_per_second > 0 && var.blob_finalizer_redis_rate_per_second <= 100
    error_message = "blob_finalizer_redis_rate_per_second must be greater than zero and at most 100."
  }
}

variable "blob_finalizer_worker_concurrency" {
  description = "Independent worker lanes per replica. Each lane is a separate Worker instance, so the ledger lease owner stays one-per-lane."
  type        = number
  default     = 8

  validation {
    condition     = var.blob_finalizer_worker_concurrency >= 1 && var.blob_finalizer_worker_concurrency <= 32 && floor(var.blob_finalizer_worker_concurrency) == var.blob_finalizer_worker_concurrency
    error_message = "blob_finalizer_worker_concurrency must be a whole number between 1 and 32."
  }
}

variable "blob_finalizer_live_lanes" {
  description = "Lanes that may poll the priority (live) queue; the rest are archive-only so they never wait on the global admission token bucket."
  type        = number
  default     = 2

  validation {
    condition     = var.blob_finalizer_live_lanes >= 0 && var.blob_finalizer_live_lanes <= var.blob_finalizer_worker_concurrency && floor(var.blob_finalizer_live_lanes) == var.blob_finalizer_live_lanes
    error_message = "blob_finalizer_live_lanes must be a whole number between 0 and blob_finalizer_worker_concurrency."
  }
}

variable "blob_finalizer_redis_batch_size" {
  description = "Live-admission token capacity and bounded publication batch size."
  type        = number
  default     = 8

  validation {
    condition     = var.blob_finalizer_redis_batch_size >= 1 && var.blob_finalizer_redis_batch_size <= 100 && floor(var.blob_finalizer_redis_batch_size) == var.blob_finalizer_redis_batch_size
    error_message = "blob_finalizer_redis_batch_size must be an integer from 1 through 100."
  }
}

variable "blob_finalizer_redis_max_inflight" {
  description = "Per-replica ceiling for concurrent live-admission waiters."
  type        = number
  default     = 8

  validation {
    condition     = var.blob_finalizer_redis_max_inflight >= 1 && var.blob_finalizer_redis_max_inflight <= 100 && floor(var.blob_finalizer_redis_max_inflight) == var.blob_finalizer_redis_max_inflight
    error_message = "blob_finalizer_redis_max_inflight must be an integer from 1 through 100."
  }
}

variable "blob_finalizer_queue_visibility_seconds" {
  description = "Initial queue visibility lease; the worker must renew this while processing."
  type        = number
  default     = 900

  validation {
    condition     = var.blob_finalizer_queue_visibility_seconds >= 120 && floor(var.blob_finalizer_queue_visibility_seconds) == var.blob_finalizer_queue_visibility_seconds
    error_message = "blob_finalizer_queue_visibility_seconds must be at least 120."
  }
}

variable "blob_finalizer_queue_renew_seconds" {
  description = "Queue visibility renewal cadence; must be shorter than the visibility lease."
  type        = number
  default     = 60

  validation {
    condition     = var.blob_finalizer_queue_renew_seconds >= 10 && floor(var.blob_finalizer_queue_renew_seconds) == var.blob_finalizer_queue_renew_seconds
    error_message = "blob_finalizer_queue_renew_seconds must be at least 10."
  }
}

variable "blob_finalizer_reconcile_enabled" {
  description = "Periodically list every allowlisted source and enqueue immutable generations. Keep true when Event Grid is unavailable; Event Grid may remain an optional duplicate trigger."
  type        = bool
  default     = true
}

variable "blob_finalizer_reconcile_interval_seconds" {
  description = "Seconds between bounded source-listing passes."
  type        = number
  default     = 60

  validation {
    condition     = var.blob_finalizer_reconcile_interval_seconds >= 10 && var.blob_finalizer_reconcile_interval_seconds <= 3600 && floor(var.blob_finalizer_reconcile_interval_seconds) == var.blob_finalizer_reconcile_interval_seconds
    error_message = "blob_finalizer_reconcile_interval_seconds must be an integer from 10 through 3600."
  }
}

variable "blob_finalizer_reconcile_list_page_size" {
  description = "Maximum Blob items requested in one reconciliation list page."
  type        = number
  default     = 100

  validation {
    condition     = var.blob_finalizer_reconcile_list_page_size >= 1 && var.blob_finalizer_reconcile_list_page_size <= 5000 && floor(var.blob_finalizer_reconcile_list_page_size) == var.blob_finalizer_reconcile_list_page_size
    error_message = "blob_finalizer_reconcile_list_page_size must be an integer from 1 through 5000."
  }
}

variable "blob_finalizer_reconcile_max_blobs_per_pass" {
  description = "Hard ceiling on listed Blob items examined in one reconciliation pass."
  type        = number
  default     = 1000

  validation {
    condition     = var.blob_finalizer_reconcile_max_blobs_per_pass >= 1 && var.blob_finalizer_reconcile_max_blobs_per_pass <= 10000 && floor(var.blob_finalizer_reconcile_max_blobs_per_pass) == var.blob_finalizer_reconcile_max_blobs_per_pass
    error_message = "blob_finalizer_reconcile_max_blobs_per_pass must be an integer from 1 through 10000."
  }
}

variable "blob_finalizer_reconcile_max_jobs_per_pass" {
  description = "Hard ceiling on immutable queue jobs accepted in one reconciliation pass."
  type        = number
  default     = 100

  validation {
    condition     = var.blob_finalizer_reconcile_max_jobs_per_pass >= 1 && var.blob_finalizer_reconcile_max_jobs_per_pass <= 10000 && floor(var.blob_finalizer_reconcile_max_jobs_per_pass) == var.blob_finalizer_reconcile_max_jobs_per_pass
    error_message = "blob_finalizer_reconcile_max_jobs_per_pass must be an integer from 1 through 10000."
  }
}

variable "blob_finalizer_reconcile_claim_ttl_seconds" {
  description = "Short Cosmos dispatch-claim TTL used to recover a crash before queue send."
  type        = number
  default     = 300

  validation {
    condition     = var.blob_finalizer_reconcile_claim_ttl_seconds >= 30 && var.blob_finalizer_reconcile_claim_ttl_seconds <= 3600 && floor(var.blob_finalizer_reconcile_claim_ttl_seconds) == var.blob_finalizer_reconcile_claim_ttl_seconds
    error_message = "blob_finalizer_reconcile_claim_ttl_seconds must be an integer from 30 through 3600."
  }
}

variable "blob_finalizer_reconcile_retry_after_seconds" {
  description = "Durable per-generation suppression window after a successful queue send; queue redelivery remains the primary retry path."
  type        = number
  default     = 21600

  validation {
    condition     = var.blob_finalizer_reconcile_retry_after_seconds >= 60 && var.blob_finalizer_reconcile_retry_after_seconds <= 604800 && floor(var.blob_finalizer_reconcile_retry_after_seconds) == var.blob_finalizer_reconcile_retry_after_seconds
    error_message = "blob_finalizer_reconcile_retry_after_seconds must be an integer from 60 seconds through seven days."
  }
}

variable "blob_finalizer_redis_headroom_rules" {
  description = "Explicit Redis consumer-group health gates applied before live Blob intervals are admitted. Empty is safe by default and blocks active mode; include every possible admission ring plus its required detector/voice/candidate/validator dependencies."
  type = list(object({
    admission_stream = string
    stream           = string
    group            = string
    max_pending      = number
    max_lag_ms       = number
  }))
  default = []

  validation {
    condition = alltrue([
      for rule in var.blob_finalizer_redis_headroom_rules :
      trimspace(rule.admission_stream) == rule.admission_stream &&
      rule.admission_stream != "" &&
      trimspace(rule.stream) == rule.stream &&
      rule.stream != "" &&
      trimspace(rule.group) == rule.group &&
      rule.group != "" &&
      rule.max_pending > 0 &&
      floor(rule.max_pending) == rule.max_pending &&
      rule.max_lag_ms > 0 &&
      floor(rule.max_lag_ms) == rule.max_lag_ms
      ]) && length(distinct([
        for rule in var.blob_finalizer_redis_headroom_rules : jsonencode([
          rule.admission_stream,
          rule.stream,
          rule.group,
        ])
    ])) == length(var.blob_finalizer_redis_headroom_rules)
    error_message = "Redis headroom rules require non-empty exact stream/group names, positive integer ceilings, and unique admission_stream/stream/group identities."
  }
}

# Full-fidelity raw recovery is physically separated from the reader-facing
# archive. Object versioning and soft delete are defense-in-depth; application
# completion proof, not age, is the only permitted state transition to Archive.
resource "azurerm_storage_account" "blob_finalizer_recovery" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name                     = var.blob_finalizer_recovery_account_name
  resource_group_name      = data.azurerm_resource_group.rg.name
  location                 = var.location
  account_tier             = "Standard"
  account_kind             = "StorageV2"
  account_replication_type = "LRS"
  access_tier              = "Hot"

  https_traffic_only_enabled      = true
  min_tls_version                 = "TLS1_2"
  allow_nested_items_to_be_public = false
  public_network_access_enabled   = true
  shared_access_key_enabled       = local.blob_finalizer_account_key_auth
  local_user_enabled              = false
  default_to_oauth_authentication = local.blob_finalizer_managed_identity_auth

  blob_properties {
    versioning_enabled  = true
    change_feed_enabled = true

    delete_retention_policy {
      days                     = 30
      permanent_delete_enabled = false
    }

    container_delete_retention_policy {
      days = 30
    }
  }

  tags = merge(var.tags, {
    plane      = "blob-finalizer"
    data_class = "restricted-recovery"
  })

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_storage_container" "blob_finalizer_recovery" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name                  = var.blob_finalizer_recovery_container_name
  storage_account_id    = azurerm_storage_account.blob_finalizer_recovery[0].id
  container_access_type = "private"

  lifecycle {
    prevent_destroy = true
  }
}

# This container is separate from indefinite raw recovery and quarantine. The
# worker writes an exact, verified source-generation safety copy here before it
# performs the proof-gated landing delete. It uses the existing recovery-account
# credential; no additional identity grant or secret is needed.
resource "azurerm_storage_container" "blob_finalizer_delete_hold" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name                  = var.blob_finalizer_delete_hold_container_name
  storage_account_id    = azurerm_storage_account.blob_finalizer_recovery[0].id
  container_access_type = "private"

  lifecycle {
    prevent_destroy = true

    precondition {
      condition = (
        var.blob_finalizer_delete_hold_container_name != var.blob_finalizer_recovery_container_name &&
        var.blob_finalizer_delete_hold_container_name != var.blob_finalizer_quarantine_container_name
      )
      error_message = "The Blob Finalizer delete-hold container must be distinct from raw recovery and quarantine."
    }
  }
}

resource "azurerm_storage_container" "blob_finalizer_quarantine" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name                  = var.blob_finalizer_quarantine_container_name
  storage_account_id    = azurerm_storage_account.blob_finalizer_recovery[0].id
  container_access_type = "private"

  lifecycle {
    prevent_destroy = true
  }
}

# A Storage account has one lifecycle management policy. This is intentionally
# the recovery account's only policy and its only rule matches the dedicated
# delete-hold container. Raw recovery and quarantine are not prefix matches and
# therefore retain their no-age-delete contract. Eligibility begins only after
# the configured age is exceeded; execution is asynchronous and can lag one or
# more policy runs, so the threshold is not a precise wall-clock deadline.
resource "azurerm_storage_management_policy" "blob_finalizer_recovery" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  storage_account_id = azurerm_storage_account.blob_finalizer_recovery[0].id

  rule {
    name    = "delete-verified-source-hold"
    enabled = true

    filters {
      prefix_match = ["${var.blob_finalizer_delete_hold_container_name}/"]
      blob_types   = ["blockBlob"]
    }

    actions {
      base_blob {
        delete_after_days_since_modification_greater_than = var.blob_finalizer_delete_hold_after_days
      }
      # Versioning can turn a lifecycle-deleted base Blob into a prior version.
      # Delete those versions on the same bounded schedule so temporary holds
      # cannot become permanent storage. The container prefix still excludes
      # raw recovery and quarantine; 30-day soft delete remains defense-in-depth.
      version {
        delete_after_days_since_creation = var.blob_finalizer_delete_hold_after_days
      }
      # A current Blob cannot be lifecycle-deleted while a snapshot remains.
      # Cover snapshots under the same narrowly scoped hold prefix so an
      # accidental/manual snapshot cannot defeat the bounded-retention contract.
      snapshot {
        delete_after_days_since_creation_greater_than = var.blob_finalizer_delete_hold_after_days
      }
    }
  }

  depends_on = [azurerm_storage_container.blob_finalizer_delete_hold]

  lifecycle {
    prevent_destroy = true

    precondition {
      condition = (
        var.blob_finalizer_delete_hold_container_name != var.blob_finalizer_recovery_container_name &&
        var.blob_finalizer_delete_hold_container_name != var.blob_finalizer_quarantine_container_name
      )
      error_message = "The recovery-account lifecycle rule may target only a delete-hold container distinct from raw recovery and quarantine."
    }
  }
}

# Shadow publication is physically separated from canonical audio. The archive
# account lifecycle policy is prefix-scoped to the canonical container, so this
# protected container has no age-tiering or age-deletion rule.
resource "azurerm_storage_container" "blob_finalizer_shadow" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name                  = var.blob_finalizer_shadow_container_name
  storage_account_id    = azurerm_storage_account.audio.id
  container_access_type = "private"

  lifecycle {
    prevent_destroy = true
  }
}

# Account-key shadow processing must not receive the production archive key.
# Keep the original archive-account shadow container above in state; this
# additive container lives with the isolated copied source and remains after a
# later active cutover.
resource "azurerm_storage_container" "blob_finalizer_account_key_shadow" {
  count = (
    var.blob_finalizer_infrastructure_enabled &&
    local.blob_finalizer_account_key_auth &&
    local.blob_finalizer_shadow_uses_source_account &&
    contains(keys(data.azurerm_storage_account.blob_finalizer_source), var.blob_finalizer_shadow_account_source_alias)
  ) ? 1 : 0

  name = var.blob_finalizer_shadow_container_name
  storage_account_id = (
    data.azurerm_storage_account.blob_finalizer_source[var.blob_finalizer_shadow_account_source_alias].id
  )
  container_access_type = "private"

  lifecycle {
    prevent_destroy = true

    precondition {
      condition     = !local.blob_finalizer_mode_shadow || local.blob_finalizer_shadow_account_source_valid
      error_message = "The account-key shadow container requires an allowlisted shadow_copy source alias outside the production archive account."
    }
  }
}

# Isolate the scaler's unavoidable account-key secret in an account containing
# queue messages only. No Blob containers or lifecycle policy are created here.
resource "azurerm_storage_account" "blob_finalizer_queue" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name                     = var.blob_finalizer_queue_account_name
  resource_group_name      = data.azurerm_resource_group.rg.name
  location                 = var.location
  account_tier             = "Standard"
  account_kind             = "StorageV2"
  account_replication_type = "LRS"

  https_traffic_only_enabled      = true
  min_tls_version                 = "TLS1_2"
  allow_nested_items_to_be_public = false
  public_network_access_enabled   = true
  shared_access_key_enabled       = true
  default_to_oauth_authentication = local.blob_finalizer_managed_identity_auth

  tags = merge(var.tags, {
    plane      = "blob-finalizer"
    data_class = "queue-only"
  })

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_storage_queue" "blob_finalizer_jobs" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name               = var.blob_finalizer_queue_name
  storage_account_id = azurerm_storage_account.blob_finalizer_queue[0].id

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_storage_queue" "blob_finalizer_live_jobs" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name               = var.blob_finalizer_live_queue_name
  storage_account_id = azurerm_storage_account.blob_finalizer_queue[0].id

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_cosmosdb_sql_container" "blob_source_ledger" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name                = var.blob_finalizer_ledger_container_name
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/source_key"]

  # No default_ttl: source identity, completion proof, recovery checksum, and
  # quarantine state must not disappear because a job is old.
  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_user_assigned_identity" "blob_finalizer" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name                = "drone-audio-blob-finalizer-id"
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = local.compute_location
  tags                = merge(var.tags, { plane = "blob-finalizer" })

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_role_assignment" "blob_finalizer_acr_pull" {
  count = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_managed_identity_auth && var.blob_finalizer_grant_acr_pull ? 1 : 0

  scope                = azurerm_container_registry.acr.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  principal_type       = "ServicePrincipal"
}

# Shadow mode can only read landing objects. The stronger source role does not
# exist until post-proof landing deletion is explicitly enabled.
resource "azurerm_role_assignment" "blob_finalizer_source_reader" {
  for_each = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_managed_identity_auth && local.blob_finalizer_mode_enabled ? {
    for alias, account in data.azurerm_storage_account.blob_finalizer_source : alias => account
    if contains(var.blob_finalizer_source_allowlist, alias)
  } : {}

  scope                = "${each.value.id}/blobServices/default/containers/${var.blob_finalizer_sources[each.key].container_name}"
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "blob_finalizer_source_delete" {
  for_each = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_managed_identity_auth && var.blob_finalizer_delete_landing_enabled ? {
    for alias, account in data.azurerm_storage_account.blob_finalizer_source : alias => account
    if contains(var.blob_finalizer_source_allowlist, alias)
  } : {}

  scope                = "${each.value.id}/blobServices/default/containers/${var.blob_finalizer_sources[each.key].container_name}"
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "blob_finalizer_recovery_writer" {
  count = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_managed_identity_auth ? 1 : 0

  scope                = azurerm_storage_account.blob_finalizer_recovery[0].id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "blob_finalizer_shadow_writer" {
  count = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_managed_identity_auth && var.blob_finalizer_mode == "shadow" ? 1 : 0

  scope                = azurerm_storage_container.blob_finalizer_shadow[0].id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "blob_finalizer_archive_writer" {
  count = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_managed_identity_auth && local.blob_finalizer_mode_active ? 1 : 0

  scope                = azurerm_storage_container.audio.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "blob_finalizer_queue_worker" {
  count = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_managed_identity_auth ? 1 : 0

  scope                = azurerm_storage_queue.blob_finalizer_jobs[0].id
  role_definition_name = "Storage Queue Data Contributor"
  principal_id         = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_cosmosdb_sql_role_assignment" "blob_finalizer_ledger_writer" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  role_definition_id  = "${azurerm_cosmosdb_account.detections.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002"
  principal_id        = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  scope               = "${azurerm_cosmosdb_account.detections.id}/dbs/${azurerm_cosmosdb_sql_database.main.name}/colls/${azurerm_cosmosdb_sql_container.blob_source_ledger[0].name}"
}

resource "azurerm_cosmosdb_sql_role_assignment" "blob_finalizer_catalog_writer" {
  count = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_mode_active ? 1 : 0

  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  role_definition_id  = "${azurerm_cosmosdb_account.detections.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002"
  principal_id        = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  scope               = "${azurerm_cosmosdb_account.detections.id}/dbs/${azurerm_cosmosdb_sql_database.main.name}/colls/${azurerm_cosmosdb_sql_container.audio_catalog.name}"
}

resource "azurerm_cosmosdb_sql_role_assignment" "blob_finalizer_catalog_reader" {
  count = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_mode_shadow ? 1 : 0

  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  role_definition_id  = "${azurerm_cosmosdb_account.detections.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000001"
  principal_id        = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  scope               = "${azurerm_cosmosdb_account.detections.id}/dbs/${azurerm_cosmosdb_sql_database.main.name}/colls/${azurerm_cosmosdb_sql_container.audio_catalog.name}"
}

resource "azurerm_cosmosdb_sql_role_assignment" "blob_finalizer_soh_writer" {
  count = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_mode_active ? 1 : 0

  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  role_definition_id  = "${azurerm_cosmosdb_account.detections.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002"
  principal_id        = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  scope               = "${azurerm_cosmosdb_account.detections.id}/dbs/${azurerm_cosmosdb_sql_database.main.name}/colls/${azurerm_cosmosdb_sql_container.soh_history.name}"
}

# Gov token devices are idempotently auto-enrolled while their first source is
# archived. This custom role can create a missing slot but cannot read, replace,
# upsert, query, or delete signing state.
resource "azurerm_cosmosdb_sql_role_definition" "blob_finalizer_device_enroller" {
  count = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_mode_active ? 1 : 0

  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  name                = "Blob Finalizer Device Enroller"
  type                = "CustomRole"
  assignable_scopes = [
    "${azurerm_cosmosdb_account.detections.id}/dbs/${azurerm_cosmosdb_sql_database.main.name}/colls/${azurerm_cosmosdb_sql_container.device_slots.name}"
  ]

  permissions {
    data_actions = [
      "Microsoft.DocumentDB/databaseAccounts/readMetadata",
      "Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers/items/create",
    ]
  }
}

resource "azurerm_cosmosdb_sql_role_assignment" "blob_finalizer_device_enroller" {
  count = var.blob_finalizer_infrastructure_enabled && local.blob_finalizer_mode_active ? 1 : 0

  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  role_definition_id  = azurerm_cosmosdb_sql_role_definition.blob_finalizer_device_enroller[0].id
  principal_id        = azurerm_user_assigned_identity.blob_finalizer[0].principal_id
  scope               = "${azurerm_cosmosdb_account.detections.id}/dbs/${azurerm_cosmosdb_sql_database.main.name}/colls/${azurerm_cosmosdb_sql_container.device_slots.name}"
}

resource "azurerm_container_app" "blob_finalizer" {
  count = var.blob_finalizer_infrastructure_enabled ? 1 : 0

  name                         = "drone-audio-blob-finalizer"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = data.azurerm_resource_group.rg.name
  revision_mode                = "Single"
  tags                         = merge(var.tags, { plane = "blob-finalizer" })

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.blob_finalizer[0].id]
  }

  dynamic "registry" {
    for_each = local.blob_finalizer_acr_admin_auth ? [] : [1]
    content {
      server   = azurerm_container_registry.acr.login_server
      identity = azurerm_user_assigned_identity.blob_finalizer[0].id
    }
  }
  dynamic "registry" {
    for_each = local.blob_finalizer_acr_admin_auth ? [1] : []
    content {
      server               = azurerm_container_registry.acr.login_server
      username             = azurerm_container_registry.acr.admin_username
      password_secret_name = "acr-password"
    }
  }

  # KEDA requires a connection-string secret for the Azure Queue scale rule.
  # In account-key mode the worker reuses it; in managed-identity mode only the
  # scaler sees the key and the worker continues to use RBAC.
  secret {
    name  = "queue-scaler-connection"
    value = sensitive(azurerm_storage_account.blob_finalizer_queue[0].primary_connection_string)
  }
  secret {
    name  = "redis-url"
    value = local.redis_url
  }
  dynamic "secret" {
    for_each = local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_enabled ? [1] : []
    content {
      name  = "source-connection-strings"
      value = local.blob_finalizer_source_connection_strings_json
    }
  }
  dynamic "secret" {
    for_each = local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_enabled ? [1] : []
    content {
      name  = "recovery-connection-string"
      value = sensitive(azurerm_storage_account.blob_finalizer_recovery[0].primary_connection_string)
    }
  }
  dynamic "secret" {
    for_each = local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_enabled ? [1] : []
    content {
      name  = "archive-connection-string"
      value = local.blob_finalizer_archive_connection_string
    }
  }
  dynamic "secret" {
    for_each = local.blob_finalizer_acr_admin_auth ? [1] : []
    content {
      name  = "acr-password"
      value = sensitive(azurerm_container_registry.acr.admin_password)
    }
  }

  template {
    min_replicas                     = local.blob_finalizer_mode_enabled ? var.blob_finalizer_min_replicas : 0
    max_replicas                     = var.blob_finalizer_max_replicas
    polling_interval_in_seconds      = 10
    cooldown_period_in_seconds       = 300
    termination_grace_period_seconds = 120

    container {
      name   = "blob-finalizer"
      image  = local.blob_finalizer_image
      cpu    = var.blob_finalizer_cpu
      memory = var.blob_finalizer_memory

      env {
        name  = "FINALIZER_MODE"
        value = var.blob_finalizer_mode
      }
      env {
        name  = "FINALIZER_STORAGE_AUTH_MODE"
        value = var.blob_finalizer_storage_auth_mode
      }
      env {
        name  = "FINALIZER_SOURCE_ALLOWLIST_JSON"
        value = local.blob_finalizer_source_allowlist_json
      }
      env {
        name  = "FINALIZER_SOURCE_CONFIG_JSON"
        value = local.blob_finalizer_source_config_json
      }
      dynamic "env" {
        for_each = local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_enabled ? [1] : []
        content {
          name        = "FINALIZER_SOURCE_CONNECTION_STRINGS_JSON"
          secret_name = "source-connection-strings"
        }
      }
      env {
        name  = "FINALIZER_QUEUE_ACCOUNT_URL"
        value = azurerm_storage_account.blob_finalizer_queue[0].primary_queue_endpoint
      }
      dynamic "env" {
        for_each = local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_enabled ? [1] : []
        content {
          name        = "FINALIZER_QUEUE_CONNECTION_STRING"
          secret_name = "queue-scaler-connection"
        }
      }
      env {
        name  = "FINALIZER_QUEUE_NAME"
        value = azurerm_storage_queue.blob_finalizer_jobs[0].name
      }
      env {
        name  = "FINALIZER_LIVE_QUEUE_NAME"
        value = azurerm_storage_queue.blob_finalizer_live_jobs[0].name
      }
      env {
        name  = "FINALIZER_LIVE_DEMOTION_ENABLED"
        value = tostring(var.blob_finalizer_live_demotion_enabled)
      }
      env {
        name  = "FINALIZER_QUEUE_VISIBILITY_S"
        value = tostring(var.blob_finalizer_queue_visibility_seconds)
      }
      env {
        name  = "FINALIZER_QUEUE_RENEW_S"
        value = tostring(var.blob_finalizer_queue_renew_seconds)
      }
      env {
        name  = "FINALIZER_RECONCILE_ENABLED"
        value = tostring(var.blob_finalizer_reconcile_enabled)
      }
      env {
        name  = "FINALIZER_RECONCILE_INTERVAL_S"
        value = tostring(var.blob_finalizer_reconcile_interval_seconds)
      }
      env {
        name  = "FINALIZER_RECONCILE_LIST_PAGE_SIZE"
        value = tostring(var.blob_finalizer_reconcile_list_page_size)
      }
      env {
        name  = "FINALIZER_RECONCILE_MAX_BLOBS_PER_PASS"
        value = tostring(var.blob_finalizer_reconcile_max_blobs_per_pass)
      }
      env {
        name  = "FINALIZER_RECONCILE_MAX_JOBS_PER_PASS"
        value = tostring(var.blob_finalizer_reconcile_max_jobs_per_pass)
      }
      env {
        name  = "FINALIZER_RECONCILE_CLAIM_TTL_S"
        value = tostring(var.blob_finalizer_reconcile_claim_ttl_seconds)
      }
      env {
        name  = "FINALIZER_RECONCILE_RETRY_AFTER_S"
        value = tostring(var.blob_finalizer_reconcile_retry_after_seconds)
      }
      env {
        name  = "FINALIZER_MAX_DEQUEUE"
        value = "5"
      }
      env {
        name  = "FINALIZER_RECOVERY_ACCOUNT_URL"
        value = azurerm_storage_account.blob_finalizer_recovery[0].primary_blob_endpoint
      }
      dynamic "env" {
        for_each = local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_enabled ? [1] : []
        content {
          name        = "FINALIZER_RECOVERY_CONNECTION_STRING"
          secret_name = "recovery-connection-string"
        }
      }
      env {
        name  = "FINALIZER_RECOVERY_CONTAINER"
        value = azurerm_storage_container.blob_finalizer_recovery[0].name
      }
      env {
        name  = "FINALIZER_DELETE_HOLD_CONTAINER"
        value = azurerm_storage_container.blob_finalizer_delete_hold[0].name
      }
      env {
        name  = "FINALIZER_QUARANTINE_CONTAINER"
        value = azurerm_storage_container.blob_finalizer_quarantine[0].name
      }
      env {
        name  = "FINALIZER_DELETE_LANDING_ENABLED"
        value = tostring(var.blob_finalizer_delete_landing_enabled)
      }
      env {
        name  = "FINALIZER_DELETE_SOURCE_ALLOWLIST_JSON"
        value = jsonencode(sort(tolist(var.blob_finalizer_delete_source_allowlist)))
      }
      env {
        name  = "FINALIZER_TIER_RECOVERY_ENABLED"
        value = tostring(var.blob_finalizer_archive_recovery_enabled)
      }
      env {
        name  = "FINALIZER_RAW_DELETE_ENABLED"
        value = "false"
      }
      env {
        name  = "FINALIZER_CATALOG_REQUIRED"
        value = tostring(local.blob_finalizer_mode_active)
      }
      env {
        name  = "FINALIZER_SOH_REQUIRED"
        value = tostring(local.blob_finalizer_mode_active)
      }
      env {
        name  = "FINALIZER_SOURCE_LEASE_MS"
        value = "180000"
      }
      env {
        name  = "FINALIZER_ARCHIVE_HOLE_WINDOW_SECONDS"
        value = tostring(var.blob_finalizer_archive_hole_window_seconds)
      }
      env {
        name  = "FINALIZER_ARCHIVE_NON_OWA_HOLE_WINDOW_SECONDS"
        value = tostring(var.blob_finalizer_archive_non_owa_hole_window_seconds)
      }
      env {
        name  = "FINALIZER_ARCHIVE_PARTITION_CUTOVER_MS"
        value = tostring(var.blob_finalizer_archive_partition_cutover_ms)
      }
      env {
        name  = "FINALIZER_ARCHIVE_POST_CUTOVER_WINDOW_SECONDS"
        value = tostring(var.blob_finalizer_archive_post_cutover_window_seconds)
      }
      env {
        name        = "FINALIZER_REDIS_URL"
        secret_name = "redis-url"
      }
      env {
        name  = "FINALIZER_REDIS_RATE_PER_SECOND"
        value = tostring(var.blob_finalizer_redis_rate_per_second)
      }

      env {
        name  = "FINALIZER_WORKER_CONCURRENCY"
        value = tostring(var.blob_finalizer_worker_concurrency)
      }

      env {
        name  = "FINALIZER_LIVE_LANES"
        value = tostring(var.blob_finalizer_live_lanes)
      }
      env {
        name  = "FINALIZER_REDIS_BATCH_SIZE"
        value = tostring(var.blob_finalizer_redis_batch_size)
      }
      env {
        name  = "FINALIZER_REDIS_MAX_INFLIGHT"
        value = tostring(var.blob_finalizer_redis_max_inflight)
      }
      env {
        name  = "FINALIZER_REDIS_HEADROOM_RULES_JSON"
        value = local.blob_finalizer_redis_headroom_rules_json
      }
      env {
        name  = "FINALIZER_VOICE_THRESHOLD"
        value = "0.5"
      }
      env {
        name  = "FINALIZER_COSMOS_ENDPOINT"
        value = azurerm_cosmosdb_account.detections.endpoint
      }
      env {
        name  = "FINALIZER_COSMOS_DATABASE"
        value = azurerm_cosmosdb_sql_database.main.name
      }
      env {
        name  = "FINALIZER_LEDGER_CONTAINER"
        value = azurerm_cosmosdb_sql_container.blob_source_ledger[0].name
      }
      env {
        name  = "FINALIZER_SOH_CONTAINER"
        value = azurerm_cosmosdb_sql_container.soh_history.name
      }

      # Reuse the stream archiver's canonical publisher configuration exactly.
      env {
        name  = "ARCHIVER_BLOB_ACCOUNT_URL"
        value = local.blob_finalizer_archive_account_url
      }
      dynamic "env" {
        for_each = local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_enabled ? [1] : []
        content {
          name        = "ARCHIVER_BLOB_CONNECTION_STRING"
          secret_name = "archive-connection-string"
        }
      }
      env {
        name = "ARCHIVER_BLOB_CONTAINER"
        value = (
          local.blob_finalizer_mode_active ?
          azurerm_storage_container.audio.name :
          (
            local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_shadow && local.blob_finalizer_shadow_account_source_valid ?
            azurerm_storage_container.blob_finalizer_account_key_shadow[0].name :
            azurerm_storage_container.blob_finalizer_shadow[0].name
          )
        )
      }
      env {
        name  = "ARCHIVER_SIM_PREFIX"
        value = var.sim_prefix
      }
      env {
        name  = "ARCHIVER_PROD_PREFIX"
        value = var.prod_prefix
      }
      env {
        name  = "ARCHIVER_MANIFEST_PREFIX"
        value = var.manifest_prefix
      }
      env {
        name  = "ARCHIVER_CATALOG_ENABLED"
        value = tostring(local.blob_finalizer_mode_enabled)
      }
      env {
        name  = "ARCHIVER_CATALOG_COSMOS_ENDPOINT"
        value = azurerm_cosmosdb_account.detections.endpoint
      }
      env {
        name  = "ARCHIVER_CATALOG_COSMOS_DATABASE"
        value = azurerm_cosmosdb_sql_database.main.name
      }
      env {
        name  = "ARCHIVER_CATALOG_COSMOS_CONTAINER"
        value = azurerm_cosmosdb_sql_container.audio_catalog.name
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.blob_finalizer[0].client_id
      }

      # Explicit bounded-decoder defaults. The application rejects chunks or
      # expanded ZIPs that exceed these contracts.
      env {
        name  = "FINALIZER_DOWNLOAD_CHUNK_BYTES"
        value = tostring(4 * 1024 * 1024)
      }
      env {
        name  = "FINALIZER_SPOOL_MEMORY_BYTES"
        value = tostring(8 * 1024 * 1024)
      }
      env {
        name = "FINALIZER_MAX_SOURCE_BYTES"
        # The 2-vCPU Container App has 8 GiB total ephemeral storage. Leave
        # 2 GiB of headroom beyond the source spool for runtime scratch data.
        value = tostring(6 * 1024 * 1024 * 1024)
      }
      env {
        name  = "FINALIZER_MAX_ZIP_MEMBERS"
        value = "2"
      }
      env {
        name  = "FINALIZER_MAX_EXPANDED_BYTES"
        value = tostring(64 * 1024 * 1024 * 1024)
      }
      env {
        name  = "FINALIZER_MAX_COMPRESSION_RATIO"
        value = "200"
      }
      env {
        name  = "FINALIZER_MAX_METADATA_BYTES"
        value = tostring(1024 * 1024)
      }
      env {
        name  = "FINALIZER_MAX_SAMPLE_RATE_HZ"
        value = "192000"
      }
      env {
        name  = "FINALIZER_MAX_CHANNELS"
        value = "32"
      }
      env {
        name  = "FINALIZER_MAX_INTERVAL_PCM_BYTES"
        value = tostring(64 * 1024 * 1024)
      }
      env {
        name  = "FINALIZER_MAX_ARCHIVE_PCM_BYTES"
        value = tostring(256 * 1024 * 1024)
      }
      env {
        name  = "FINALIZER_MAX_HOUR_WORKING_SET_BYTES"
        value = tostring(512 * 1024 * 1024)
      }
      env {
        name  = "FINALIZER_BURST_SECONDS"
        value = "5"
      }
      env {
        name  = "FINALIZER_LIVE_WINDOW_MS"
        value = tostring(30 * 60 * 1000)
      }
      env {
        name  = "FINALIZER_MAX_FUTURE_SKEW_MS"
        value = tostring(5 * 60 * 1000)
      }
    }

    dynamic "azure_queue_scale_rule" {
      for_each = local.blob_finalizer_mode_enabled ? [1] : []
      content {
        name         = "blob-finalizer-queue"
        queue_name   = azurerm_storage_queue.blob_finalizer_jobs[0].name
        queue_length = 1

        authentication {
          secret_name       = "queue-scaler-connection"
          trigger_parameter = "connection"
        }
      }
    }

    dynamic "azure_queue_scale_rule" {
      for_each = local.blob_finalizer_mode_enabled ? [1] : []
      content {
        name         = "blob-finalizer-live-queue"
        queue_name   = azurerm_storage_queue.blob_finalizer_live_jobs[0].name
        queue_length = 1

        authentication {
          secret_name       = "queue-scaler-connection"
          trigger_parameter = "connection"
        }
      }
    }
  }

  # The Blob/Queue/ACR role collections below have zero instances in
  # account_key mode, so that mode has no Microsoft.Authorization dependency.
  # Cosmos role assignments remain because Cosmos continues to use the identity.
  depends_on = [
    azurerm_role_assignment.blob_finalizer_acr_pull,
    azurerm_role_assignment.blob_finalizer_source_reader,
    azurerm_role_assignment.blob_finalizer_source_delete,
    azurerm_role_assignment.blob_finalizer_recovery_writer,
    azurerm_role_assignment.blob_finalizer_shadow_writer,
    azurerm_role_assignment.blob_finalizer_archive_writer,
    azurerm_role_assignment.blob_finalizer_queue_worker,
    azurerm_cosmosdb_sql_role_assignment.blob_finalizer_ledger_writer,
    azurerm_cosmosdb_sql_role_assignment.blob_finalizer_catalog_reader,
    azurerm_cosmosdb_sql_role_assignment.blob_finalizer_catalog_writer,
    azurerm_cosmosdb_sql_role_assignment.blob_finalizer_soh_writer,
    azurerm_cosmosdb_sql_role_assignment.blob_finalizer_device_enroller,
    # Do not add unconditional gov receiver/worker dependencies here. External
    # sources such as AWS backfill must not pull unrelated live-gov drift into a
    # targeted apply. A live-gov handoff is a separate saved-plan/drain stage;
    # the executable preconditions above still reject an unpaused cutover.
    azurerm_storage_management_policy.blob_finalizer_source,
    azurerm_storage_management_policy.blob_finalizer_recovery,
  ]

  lifecycle {
    precondition {
      condition     = !var.blob_finalizer_infrastructure_enabled || length(local.blob_finalizer_unknown_managed_source_policy_aliases) == 0
      error_message = "Every blob_finalizer_managed_source_policy_aliases entry must exist in blob_finalizer_sources."
    }
    precondition {
      condition     = var.blob_finalizer_mode == "disabled" || var.blob_finalizer_infrastructure_enabled
      error_message = "A non-disabled Blob Finalizer mode requires blob_finalizer_infrastructure_enabled=true."
    }
    precondition {
      condition = (
        !local.blob_finalizer_account_key_auth ||
        (
          azurerm_storage_account.blob_finalizer_recovery[0].shared_access_key_enabled &&
          azurerm_storage_account.blob_finalizer_queue[0].shared_access_key_enabled &&
          azurerm_container_registry.acr.admin_enabled
        )
      )
      error_message = "Blob Finalizer account_key mode requires Shared Key on the finalizer recovery/queue accounts and ACR admin credentials."
    }
    precondition {
      condition = (
        !local.blob_finalizer_account_key_auth ||
        !local.blob_finalizer_mode_shadow ||
        local.blob_finalizer_shadow_account_source_valid
      )
      error_message = "Blob Finalizer account_key shadow mode requires blob_finalizer_shadow_account_source_alias to name an allowlisted shadow_copy source in an account other than the production archive account."
    }
    precondition {
      condition     = var.blob_finalizer_mode == "disabled" || var.blob_finalizer_reconcile_enabled
      error_message = "A non-disabled Blob Finalizer requires version-aware periodic source reconciliation; Event Grid is additive only."
    }
    precondition {
      condition     = !var.blob_finalizer_delete_landing_enabled || length(var.blob_finalizer_delete_source_allowlist) > 0
      error_message = "Landing deletion requires an explicit exact-source cleanup allowlist; use one source for canary before selecting '*'."
    }
    precondition {
      condition     = local.blob_finalizer_reconcile_bounds_valid
      error_message = "Blob Finalizer reconciliation requires jobs <= listed Blobs and retry-after > dispatch-claim TTL."
    }
    precondition {
      condition     = local.blob_finalizer_archive_partition_policy_valid
      error_message = "Enabled Blob Finalizer modes require an explicit 900- or 3600-second archive hole width; a cutover must be UTC-hour-aligned and pair zero/no-cutover or 900/3600/post-cutover values."
    }
    precondition {
      condition     = var.blob_finalizer_mode == "disabled" || (length(var.blob_finalizer_source_allowlist) > 0 && length(local.blob_finalizer_unknown_sources) == 0)
      error_message = "Shadow/active mode requires a non-empty source allowlist containing only declared blob_finalizer_sources aliases."
    }
    precondition {
      condition     = var.blob_finalizer_mode == "disabled" || local.blob_finalizer_image_pinned
      error_message = "Shadow/active mode requires blob_finalizer_image pinned by immutable @sha256 digest."
    }
    precondition {
      condition = var.blob_finalizer_mode == "disabled" || (
        length(local.blob_finalizer_unknown_managed_source_policy_aliases) == 0 &&
        length(local.blob_finalizer_sources_without_managed_retention) == 0
      )
      error_message = "Shadow/active mode requires every allowlisted source to have an imported/adopted Terraform retention-only management policy."
    }
    precondition {
      condition     = local.blob_finalizer_shadow_sources_valid
      error_message = "Shadow mode may use only aliases explicitly marked shadow_copy=true and can never use the live govinboundmchmr/inbound source."
    }
    precondition {
      condition     = local.blob_finalizer_known_gov_cutover_valid
      error_message = "Active live-gov cutover requires gov_blob_consumption_paused=true, imported Terraform management of drone-audio-gov-worker, and one approved immutable receiver image containing the strict consumption gate."
    }
    precondition {
      condition = (
        var.blob_finalizer_mode == "disabled" ||
        length(local.blob_finalizer_external_source_allowlist) == 0 ||
        var.blob_finalizer_external_source_deleters_disabled
      )
      error_message = "Shadow/active mode requires an explicit attestation that external source deletion paths are disabled."
    }
    precondition {
      condition     = !local.blob_finalizer_mode_active || var.blob_finalizer_cutover_approved
      error_message = "Active mode requires blob_finalizer_cutover_approved=true after shadow parity and rollback review."
    }
    precondition {
      condition     = !local.blob_finalizer_mode_active || length(local.blob_finalizer_active_sources_without_generation_protection) == 0
      error_message = "Active mode requires generation_protection=versioning or write_once for every source; an ETag alone cannot recover a same-name overwrite or deletion."
    }
    precondition {
      condition = !local.blob_finalizer_mode_active || (
        length(var.blob_finalizer_redis_headroom_rules) > 0 &&
        length(local.blob_finalizer_missing_admission_headroom) == 0 &&
        length(local.blob_finalizer_missing_headroom_identities) == 0
      )
      error_message = "Active mode requires explicit Redis headroom rules for every current Quad, OWA archive, Navi assembler/window, hold, voice, candidate, validator, and detection-sink consumer dependency."
    }
    precondition {
      condition     = !var.blob_finalizer_delete_landing_enabled || (local.blob_finalizer_mode_active && var.blob_finalizer_cutover_approved)
      error_message = "Landing deletion requires approved active mode; raw recovery deletion remains hard-disabled."
    }
    precondition {
      condition     = !var.blob_finalizer_archive_recovery_enabled || (local.blob_finalizer_mode_active && var.blob_finalizer_cutover_approved)
      error_message = "Recovery Archive tiering requires approved active mode after canonical completion proof."
    }
    precondition {
      condition     = local.blob_finalizer_queue_lease_valid
      error_message = "Blob Finalizer queue renewal cadence must be shorter than half its visibility lease."
    }
    precondition {
      condition     = var.blob_finalizer_min_replicas <= var.blob_finalizer_max_replicas
      error_message = "blob_finalizer_min_replicas cannot exceed blob_finalizer_max_replicas."
    }

    # Unlike legacy apps, the new finalizer image and all safety/routing
    # environment are Terraform-owned for reproducible rebuilds.
  }
}

output "blob_finalizer_app" {
  description = "Blob Finalizer Container App name, or empty while infrastructure is disabled."
  value       = var.blob_finalizer_infrastructure_enabled ? azurerm_container_app.blob_finalizer[0].name : ""
}

output "blob_finalizer_recovery_account" {
  description = "Restricted raw-recovery account name, or empty while infrastructure is disabled."
  value       = var.blob_finalizer_infrastructure_enabled ? azurerm_storage_account.blob_finalizer_recovery[0].name : ""
}

output "blob_finalizer_delete_hold_container" {
  description = "Temporary source-delete safety container name, or empty while infrastructure is disabled."
  value       = var.blob_finalizer_infrastructure_enabled ? azurerm_storage_container.blob_finalizer_delete_hold[0].name : ""
}

output "blob_finalizer_shadow_container" {
  description = "Protected container selected for the current shadow mode, or empty while infrastructure is disabled."
  value = var.blob_finalizer_infrastructure_enabled ? (
    local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_shadow && local.blob_finalizer_shadow_account_source_valid ?
    azurerm_storage_container.blob_finalizer_account_key_shadow[0].name :
    azurerm_storage_container.blob_finalizer_shadow[0].name
  ) : ""
}

output "blob_finalizer_shadow_account" {
  description = "Storage account selected for the current shadow publication target, or empty while infrastructure is disabled."
  value = var.blob_finalizer_infrastructure_enabled ? (
    local.blob_finalizer_account_key_auth && local.blob_finalizer_mode_shadow && local.blob_finalizer_shadow_account_source_valid ?
    data.azurerm_storage_account.blob_finalizer_source[var.blob_finalizer_shadow_account_source_alias].name :
    azurerm_storage_account.audio.name
  ) : ""
}

output "blob_finalizer_queue" {
  description = "Queue-only account/name tuple, or null while infrastructure is disabled."
  value = var.blob_finalizer_infrastructure_enabled ? {
    account = azurerm_storage_account.blob_finalizer_queue[0].name
    queue   = azurerm_storage_queue.blob_finalizer_jobs[0].name
  } : null
}
