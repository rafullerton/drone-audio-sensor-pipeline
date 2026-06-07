# Blob lifecycle management — two rules keyed on the provenance prefix the
# archiver writes (<container>/sim/... vs <container>/prod/...).
#
# NOTE: lifecycle policies are evaluated on a daily cycle, so "days" are the
# only granularity and transitions happen on Azure's once-per-day pass — "48h"
# means "~2 daily evaluations," not a precise 48.00h timer.

resource "azurerm_storage_management_policy" "audio" {
  storage_account_id = azurerm_storage_account.audio.id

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
  # Hot (on write) -> Cool at 1 day -> Archive at >=30 days (respecting Cool's
  # 30-day floor so no early-deletion penalty), optional delete at retention.
  rule {
    name    = "prod-hot-cool-archive"
    enabled = true
    filters {
      prefix_match = ["${var.container_name}/${var.prod_prefix}"]
      blob_types   = ["blockBlob"]
    }
    actions {
      base_blob {
        tier_to_cool_after_days_since_modification_greater_than    = var.prod_cool_after_days
        tier_to_archive_after_days_since_modification_greater_than = var.prod_archive_after_days
        # 0 disables deletion (keep indefinitely); null omits the action.
        delete_after_days_since_modification_greater_than = var.prod_delete_after_days > 0 ? var.prod_delete_after_days : null
      }
    }
  }
}
