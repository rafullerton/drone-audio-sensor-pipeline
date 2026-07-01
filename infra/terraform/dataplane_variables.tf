# Variables for the data-plane runtime (Redis + ingest on Container Apps).

variable "redis_name" {
  description = "Azure Cache for Redis name (globally unique)."
  type        = string
  default     = "drone-audio-redis"
}

variable "redis_sku_name" {
  description = "Redis SKU: Basic (no SLA), Standard (replicated), or Premium."
  type        = string
  default     = "Standard"
}

variable "redis_family" {
  description = "Redis family: C (Basic/Standard) or P (Premium)."
  type        = string
  default     = "C"
}

variable "redis_capacity" {
  description = "Redis size. C1 = 1 GB; ~200 MB holds the audio_bursts stream for 300 sensors."
  type        = number
  default     = 1
}

variable "acr_name" {
  description = "Azure Container Registry name (globally unique, alphanumeric)."
  type        = string
  default     = "droneaudioacr"

  validation {
    condition     = can(regex("^[a-zA-Z0-9]{5,50}$", var.acr_name))
    error_message = "acr_name must be 5-50 alphanumeric chars."
  }
}

variable "acr_sku" {
  description = "ACR SKU."
  type        = string
  default     = "Basic"
}

variable "grant_acr_pull" {
  description = "Assign AcrPull to the ingest managed identity. Needs role-assignment rights; set false and use ACR admin creds if you lack User Access Administrator."
  type        = bool
  default     = true
}

variable "ingest_image" {
  description = "Ingest container image. Default is a public placeholder so the environment stands up before you push the real image with `az acr build`."
  type        = string
  default     = "mcr.microsoft.com/k8se/quickstart:latest"
}

variable "ingest_auth_token" {
  description = "Bearer token the phone presents to the ingest. Empty disables the check (dev only)."
  type        = string
  default     = ""
  sensitive   = true
}

# ── Device-signing ("Barrel Proof") plane — the IoT-cutover auth/mgmt env. ──
variable "ingest_auth_tokens" {
  description = "JSON {token: owner} of per-device/gateway bearer tokens (GRANITE phones, ARGOS-SH* Shaw, GOV-* feeder). Pass from Key Vault at apply; empty -> secret omitted."
  type        = string
  default     = ""
  sensitive   = true
}

variable "azure_signing_key_pem" {
  description = "EC P-256 PEM the enrollment service (Rickhouse) signs config/status/rotate responses with. Pass from Key Vault at apply; empty -> enrollment disabled."
  type        = string
  default     = ""
  sensitive   = true
}

variable "ingest_cosmos_endpoint" {
  description = "Cosmos endpoint for the device-signing registry (device_slots/device_keys/device_config)."
  type        = string
  default     = "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/"
}

variable "ingest_managed_identity_client_id" {
  description = "User-assigned MI client id ingest uses for passwordless Cosmos (DefaultAzureCredential)."
  type        = string
  default     = "9dfd30e6-bba4-4a9a-a66d-20f50b783f4f"
}

variable "ingest_enforce_signed_prefixes" {
  description = "Comma-separated device-id prefixes that MUST carry a valid signature (per-origin enforce). One prefix per site codeword (GRANITE=Patrick, IRONWOOD=Shaw, COOPER=Buffalo Trace, MESO=Camp Lejeune, BENCH=R&D); token feeders (ARGOS-SH*) exempt. Keep in sync with SITE_CODEWORDS."
  type        = string
  default     = "GRANITE-,IRONWOOD-,COOPER-,MESO-,BENCH-"
}

variable "ingest_key_ttl_s" {
  description = "Server-authoritative validity (s) of a registered/rotated device key. 90 days for steady-state phones (KeyRotator rolls before expiry); short TTLs are for rotation testing only."
  type        = number
  default     = 7776000
}

variable "ingest_device_map" {
  description = "JSON {device_id: {site, origin}} — server-stamped site/origin (a captured phone sends neither). Trailing-* keys are prefixes."
  type        = string
  default     = "{\"GRANITE-003\":{\"site\":\"Patrick\",\"origin\":\"gateway\"},\"GRANITE-004\":{\"site\":\"Patrick\",\"origin\":\"device\"},\"BLANTONS-*\":{\"site\":\"Buffalo Trace\",\"origin\":\"sim\"}}"
}

variable "ingest_enable_probes" {
  description = "Enable HTTP liveness/readiness probes (/healthz, /readyz). The public placeholder image doesn't serve them, so keep false until the real ingest image is deployed."
  type        = bool
  default     = false
}

variable "ingest_min_replicas" {
  description = "Min ingest replicas (>=1 keeps the Redis connection warm)."
  type        = number
  default     = 1
}

variable "ingest_max_replicas" {
  description = "Max ingest replicas (KEDA scales on HTTP concurrency)."
  type        = number
  default     = 5
}

variable "ingest_redis_maxlen" {
  description = "MAXLEN ingest XADDs onto audio_bursts. Must match simulator_redis_maxlen — every producer trims with its own maxlen and the lowest wins."
  type        = number
  default     = 2000
}

variable "ingest_cpu" {
  description = "vCPU per ingest replica."
  type        = number
  default     = 0.5
}

variable "ingest_memory" {
  description = "Memory per ingest replica."
  type        = string
  default     = "1Gi"
}

variable "log_analytics_retention_days" {
  description = "Log Analytics retention (days)."
  type        = number
  default     = 30
}

# --- Worker services (detector / validator / tak_publisher) ---
# Internal Container Apps (no ingress); KEDA scales them on Redis-stream backlog.
# Default images are the public placeholder so the apps stand up before
# `az acr build` pushes the real images.

variable "worker_placeholder_image" {
  description = "Placeholder image for workers until real images are pushed."
  type        = string
  default     = "mcr.microsoft.com/k8se/quickstart:latest"
}

variable "detector_image" {
  type    = string
  default = ""
}
# Primary detector model: "kilo" (Kilo Lani spectrogram CNN, 8 kHz) or
# "angels-envy" (YAMNet head, 16 kHz). Drives the detector env + scale stream.
variable "detector_primary_model" {
  description = "Stage-1 detector: angels-envy (YAMNet head, 16k, fast first pass) or kilo (Kilo Lani CNN, 8k). AE is now the first pass; Kilo moved to the validator."
  type        = string
  default     = "angels-envy"
}
variable "validator_backend" {
  description = "Stage-2 validator: ganon-v4 (production — GANON template matcher, in-process) | kilo | mock. Default MUST stay ganon-v4: a targeted apply once reverted the out-of-band live value to kilo (2026-06-12), silently swapping the production validator."
  type        = string
  default     = "ganon-v4"
}
variable "validator_image" {
  type    = string
  default = ""
}
variable "tak_publisher_image" {
  type    = string
  default = ""
}

variable "detector_min_replicas" {
  # 2 (not 1): the data->detect path is latency-critical (<1s target). At min=1
  # a burst arriving while the single replica is mid-inference queues behind it;
  # low-but-bursty traffic never builds enough PEL backlog to trip KEDA, so the
  # micro-queue shows up as a >1s tail. A warm second replica absorbs it and
  # removes the cold-start gap on restart. KEDA still scales out toward max.
  type    = number
  default = 2
}
variable "detector_max_replicas" {
  type    = number
  default = 6
}
variable "validator_min_replicas" {
  # 2 for the same latency reason as detector_min_replicas (hot path).
  type    = number
  default = 2
}
variable "ganon_v4_name" {
  description = "Label stamped on each detection's `validator` field (the GANON version, e.g. ganon-v6p). Bump per version — env-driven, no rebuild needed."
  type        = string
  default     = "ganon-v6p"
}
variable "validator_max_replicas" {
  type    = number
  default = 4
}
variable "tak_publisher_min_replicas" {
  type    = number
  default = 1
}
variable "tak_publisher_max_replicas" {
  type    = number
  default = 2
}

variable "tak_sink" {
  description = "TAK publisher sink: tak (default — sends CoT to the test receiver tak_receiver.tf, shown in the admin TAK tab), file, or drop (build + log only, no network). FreeTAKServer was removed 2026-06-13."
  type        = string
  default     = "tak"
}

# --- Cosmos DB detections store (Firestore parity) ---
variable "cosmos_account_name" {
  description = "Cosmos DB account name (globally unique, 3-44 lowercase alnum/hyphen)."
  type        = string
  default     = "drone-audio-detections"
}

variable "cosmos_sim_ttl_seconds" {
  description = "TTL for simulator (origin=sim) detection docs. Short so test runs don't accumulate."
  type        = number
  default     = 3600
}

variable "cosmos_prod_ttl_seconds" {
  description = "TTL for real-device detection docs + the container default. 31536000 = 365 days (1 year)."
  type        = number
  default     = 31536000
}

# --- Admin dashboard ---
variable "admin_image" {
  type    = string
  default = ""
}
variable "admin_require_auth" {
  description = "Require a provisioned, enabled user on every admin request (Entra Easy Auth header OR local session cookie). False = R&D open (anonymous = admin-all). Default TRUE since 2026-06-13 (first admin seeded; matches live) so a terraform apply can't silently reopen the site — only flip back to false deliberately for R&D. The seed CLI works regardless (it uses Cosmos directly). See docs/AUTH.md."
  type        = bool
  default     = true
}

# --- Review plane RETIRED 2026-06-13: drone-audio-review deleted; its sensitive
# views (Detections + Availability) moved into the authenticated admin. ---

variable "detector_cpu" {
  description = "vCPU for the detector. AE (YAMNet+head) is ~27 ms/burst (~185 sensors/replica at 1.0); right-sized to 1.0 (measured peak ~1.1 GiB). KEDA scales out on backlog."
  type        = number
  default     = 1.0
}

variable "detector_memory" {
  description = "Memory for the detector. TF + YAMNet peak ~1.1 GiB measured; 2Gi (the valid pair for cpu=1.0) gives headroom."
  type        = string
  default     = "2Gi"
}

# --- Specter: parallel 16 kHz detection branch (eval) ---
variable "enable_specter" {
  description = "Stand up the parallel 16 kHz branch: a 2nd detector on audio_bursts (16k) -> detection_candidates_16k -> the 'Specter' validator -> detections_specter (kept OFF the shared 'detections' stream so TAK isn't double-fired). Deployed 2026-06-30; default true so applies don't tear it down."
  type        = bool
  default     = true
}

variable "specter_name" {
  description = "Label stamped on Specter's detections' `validator` field (parallels ganon_v4_name for Phantom)."
  type        = string
  default     = "Specter"
}

variable "specter_min_replicas" {
  description = "Min replicas for the Specter detector + validator (eval scale)."
  type        = number
  default     = 1
}

variable "specter_max_replicas" {
  description = "Max replicas for the Specter detector + validator."
  type        = number
  default     = 3
}
