# Blob lifecycle management — prefix-scoped rules for simulator audio,
# production audio, manifests, and both durable outbox prefixes.
#
# NOTE: lifecycle policies are evaluated on a daily cycle, so "days" are the
# only granularity and transitions happen on Azure's once-per-day pass — "48h"
# means "~2 daily evaluations," not a precise 48.00h timer.

locals {
  archiver_outbox_prefixes_valid = (
    trim(var.outbox_prefix, "/ ") != "" &&
    trim(var.archiver_outbox_prefix, "/ ") != "" &&
    trim(var.outbox_prefix, "/ ") != trim(var.archiver_outbox_prefix, "/ ")
  )
}

resource "azurerm_storage_management_policy" "audio" {
  storage_account_id = azurerm_storage_account.audio.id

  lifecycle {
    precondition {
      condition     = local.archiver_outbox_prefixes_valid
      error_message = "outbox_prefix and archiver_outbox_prefix must be non-empty and distinct; Redis message ids are stream-local."
    }
  }

  # ---- SIMULATOR audio: prove costing cheaply, then disappear ----
  # Straight to Cold, deleted at ~48h. Cold carries a 90-day minimum-retention
  # floor, so deleting at day 2 incurs a small early-deletion charge on the few
  # GB of sim data — which is itself a realistic line item for the cost proof.
  rule {
    name    = "sim-cold-then-delete"
    enabled = true
    filters {
      prefix_match = ["${var.container_name}/${var.sim_prefix}"]
      blob_types   = ["blockBlob"]
    }
    actions {
      base_blob {
        tier_to_cold_after_days_since_modification_greater_than = var.sim_cold_after_days
        delete_after_days_since_modification_greater_than       = var.sim_delete_after_days
      }
    }
  }

  # ---- MANIFESTS: always-online metadata ----
  # Per-hour manifest JSON lives under its own prefix so the audio's archive
  # lifecycle never touches it. Tier to Cool at 1 day (cheap) but NEVER to
  # Archive — these are read to answer "what audio exists" without rehydrating
  # the FLAC. Tiny (~1 KB each), so Cool-forever is negligible and never blocks.
  rule {
    name    = "manifests-cool-keep-online"
    enabled = true
    filters {
      prefix_match = ["${var.container_name}/${var.manifest_prefix}"]
      blob_types   = ["blockBlob"]
    }
    actions {
      base_blob {
        tier_to_cool_after_days_since_modification_greater_than = 1
        # No tier_to_archive / delete: stay online indefinitely.
      }
    }
  }

  # ---- PRODUCTION audio: the optimized model ----
  # Hot (on write) -> Cool at 1 day -> Archive at >=60 days SINCE LAST READ.
  #
  # Archive is keyed on last-ACCESS, not last-write (requires
  # blob_properties.last_access_time_enabled in storage.tf): audio that's analyzed
  # over and over for months keeps resetting its last-access clock on each read, so
  # it stays online (Cool) and never falls to Archive while in active use. Data
  # genuinely cold for 60 days archives. Cool is the online floor — lifecycle only
  # tiers DOWN, so a job that needs Hot must set that tier explicitly.
  #
  # CAVEAT: rehydration (Set Blob Tier Archive->Cool) is NOT an access and does NOT
  # reset the clock — only reading the blob's DATA (Get Blob) does. The replay path
  # downloads each blob to process it, so that read is what holds a rehydrated blob
  # online; rehydrating without reading will re-archive on the next daily pass.
  #
  # Applied out-of-band via `az` on 2026-07-31 (was: archive at 30 days since
  # modification). tier_to_cool stays modification-based (settle to Cool at 1 day).
  rule {
    name    = "prod-hot-cool-archive"
    enabled = true
    filters {
      prefix_match = ["${var.container_name}/${var.prod_prefix}"]
      blob_types   = ["blockBlob"]
    }
    actions {
      base_blob {
        tier_to_cool_after_days_since_modification_greater_than        = var.prod_cool_after_days
        tier_to_archive_after_days_since_last_access_time_greater_than = var.prod_archive_after_days
        # 0 disables deletion (keep indefinitely); null omits the action.
        delete_after_days_since_modification_greater_than = var.prod_delete_after_days > 0 ? var.prod_delete_after_days : null
      }
    }
  }

  # ---- OUTBOX: durable pre-ACK staging, retained until commit ----
  # The archiver writes each burst here BEFORE acking it and deletes it only after
  # the corresponding hour commits or an intentional voice-policy discard (see
  # archiver main._finalize). A lifecycle rule cannot prove either condition: an
  # old blob may be the only surviving copy after its Redis stream body was
  # trimmed. It is therefore safe to lower the tier,
  # but NEVER safe to time-delete this prefix. Periodic in-process reconciliation
  # recovers stale blobs and performs the proof-based cleanup after a successful
  # hourly commit. Any unreconciled survivor remains online indefinitely.
  rule {
    name    = "outbox-cool-keep-online"
    enabled = true
    filters {
      # Primary and OWA archivers use distinct prefixes because Redis stream ids
      # are only unique within one stream. Neither prefix may be time-deleted.
      prefix_match = [
        "${var.container_name}/${var.outbox_prefix}/",
        "${var.container_name}/${var.archiver_outbox_prefix}/",
      ]
      blob_types = ["blockBlob"]
    }
    actions {
      base_blob {
        tier_to_cool_after_days_since_modification_greater_than = var.outbox_cool_after_days
        # No Archive/delete: a stranded blob may still be the only audio copy.
      }
    }
  }
}
