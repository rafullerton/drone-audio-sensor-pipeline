# Cosmos DB — the detections store (Firestore parity).
#
# GCP mirrored each detection to Firestore detections/{id} with a TTL so the
# admin could cheaply query "recent detections". Cosmos serverless is the
# Azure-native equivalent with built-in TTL: the container's default_ttl expires
# detection docs automatically (1 h by default), so the store stays small and
# cheap without a cleanup job. The validator writes here (passwordless, via its
# managed identity) in addition to the Redis detections stream.

resource "azurerm_cosmosdb_account" "detections" {
  name                = var.cosmos_account_name
  resource_group_name = data.azurerm_resource_group.rg.name
  # Co-located with the compute plane (usgovtexas) since 2026-06-11 — the
  # validator's confirm path was paying ~30-40 ms cross-region per Cosmos
  # round-trip when this lived in usgovvirginia. Serverless Cosmos is
  # single-region, so the move was a NEW account (the "-tx" name) + data copy +
  # app repoint, not a geo_location change. Region is still force-new: moving it
  # again means another full migration, never an in-place apply.
  location   = local.compute_location
  offer_type = "Standard"
  kind       = "GlobalDocumentDB"

  consistency_policy {
    consistency_level = "Session"
  }
  geo_location {
    location          = local.compute_location
    failover_priority = 0
  }
  capabilities {
    name = "EnableServerless"
  }

  tags = var.tags

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_cosmosdb_sql_database" "main" {
  name                = "drone"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_cosmosdb_sql_container" "detections" {
  name                = "detections"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/device_id"]
  # Container default = the prod retention (30 days). The validator writes a
  # per-doc `ttl` per origin, so simulator detections override this to a short
  # expiry while real-device detections fall back to the 30-day default.
  default_ttl = var.cosmos_prod_ttl_seconds
}

# Signature library (the review/QST plane). Analyst-curated acoustic signatures
# are app-owned, durable, MUTABLE state — unlike detections, they must NOT
# expire, so this container has NO default_ttl. Partitioned by /site. The review
# app reads/writes it with the same managed identity (the account-scoped Cosmos
# Data Contributor role below already covers every container).
resource "azurerm_cosmosdb_sql_container" "signatures" {
  name                = "signatures"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/site"]
  # No default_ttl on purpose — signatures persist indefinitely.
}

# Audio catalog — the "what audio exists" index (one doc per hourly FLAC blob).
# The archiver upserts here so availability lookups ("what do we have for device
# X / is hour H online or in Archive") never walk the blob store or rehydrate.
# Partitioned by /device_id (a device's timeline is one partition). TTL enabled
# with NO default expiry (-1) — prod catalog docs persist as long as the audio
# (kept indefinitely); the archiver sets a per-doc TTL only on sim docs so they
# expire with their ~48h blobs.
resource "azurerm_cosmosdb_sql_container" "audio_catalog" {
  name                = "audio_catalog"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/device_id"]
  # -1 = TTL on, no default expiry: only docs carrying a per-doc ttl (sim docs,
  # archiver CATALOG_SIM_TTL_SECONDS) ever expire. This was unset until 2026-08,
  # and Cosmos IGNORES item-level ttl while the container doesn't enable TTL —
  # so expired sim docs never left (verified live 2026-08-05: 671 zombie docs
  # pointing at blobs the sim lifecycle rule deleted back in June). Applying
  # this purges those within seconds.
  default_ttl = -1

  lifecycle {
    prevent_destroy = true
  }
}

# Admin auth — the users store (credential vault + email->sites authorization
# map) and the audit trail. Both written by the admin via the SAME shared
# managed identity (ingest), which already holds account-scoped Cosmos Data
# Contributor below, so no extra role grant is needed.
#
# users: one doc per email, partition key /id (= email). Durable — NO default_ttl
# (operators must not silently expire). Tiny, low-RU.
resource "azurerm_cosmosdb_sql_container" "users" {
  name                = "users"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/id"]
  # No default_ttl — user records persist until explicitly removed.
}

# audit: append-only auth + user-admin events, partition key /actor. default_ttl
# = 1 year (the app also stamps the same per-doc ttl); old events self-expire.
resource "azurerm_cosmosdb_sql_container" "audit" {
  name                = "audit"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/actor"]
  default_ttl         = 31536000 # 1 year
}

# SoH history — one doc per signed /v1/soh heartbeat (ingest writes, admin reads).
# Turns the point-in-time Redis `sensors:soh` (latest only) into a queryable
# per-device time series: battery %, temp, charging, RSSI trends. Docs store the
# verified payload AS-IS (schema-less — sensor types report different fields),
# partitioned by /device_id so a device's timeline is a single-partition range
# query (same shape as detections/audio_catalog).
#
# RETENTION: default_ttl = -1 = TTL enabled but NO default expiry, so **every
# heartbeat is kept indefinitely** (full long-term history). Per-doc `ttl` still
# overrides (e.g. a short-lived test device self-expires). Docs are tiny (~0.7 KB);
# storage grows ~0.4 GB/sensor/yr at a 60 s cadence (~$0.10/mo/sensor-yr). At large
# fleets the levers are per-device soh_interval_s (COST_MODEL lever #3) and, for
# dense multi-year charts, downsampled rollups — NOT deleting raw history.
#
# INDEXING: lean policy for a keep-forever time series — the only query is a
# single-partition range on captured_ms, so index just captured_ms (+ id) and
# EXCLUDE the free-form SoH payload. Keeps write RU + index storage flat as the
# history grows (the payload is still stored + returned, just not indexed).
resource "azurerm_cosmosdb_sql_container" "soh_history" {
  name                = "soh_history"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/device_id"]
  default_ttl         = -1 # keep forever (per-doc ttl may still override)

  indexing_policy {
    indexing_mode = "consistent"
    included_path { path = "/captured_ms/?" } # range + ORDER BY predicate
    excluded_path { path = "/*" }             # don't index the schema-less SoH payload (id auto-indexed)
  }

  lifecycle {
    prevent_destroy = true
  }
}

# ---- Magnetometer anomaly events ----
#
# One doc per detected excursion: sensor, time, duration, peak, azimuth. Written
# ONLY here — the mag path has no Redis ring by design, and the waveform itself is
# already durable in blob under mag/<SENSOR>/. Partition by /device_id like
# soh_history + detections, so one sensor's timeline is a single-partition range
# query; id = "{sensor}:{start_ms}" makes a replayed frame upsert over itself.
#
# 365-day TTL matches `detections` — these are detection-class events and are
# tiny (~400 B, well under 1k docs/mo at the current fleet).
#
# NOTE: created out of band via `az cosmosdb sql container create` on 2026-08-17
# because this working copy is drifted from live (see README — do NOT blind
# apply). Declared here so the next reconcile adopts it rather than proposing a
# create; import with:
#   terraform import azurerm_cosmosdb_sql_container.mag_anomalies \
#     /subscriptions/<sub>/resourceGroups/BattleLabAFTAC/providers/Microsoft.DocumentDB/databaseAccounts/drone-audio-detections-mchmr-tx/sqlDatabases/drone/containers/mag_anomalies
resource "azurerm_cosmosdb_sql_container" "mag_anomalies" {
  name                = "mag_anomalies"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/device_id"]
  default_ttl         = 31536000 # 365 d, same as detections

  indexing_policy {
    indexing_mode = "consistent"
    included_path { path = "/start_ms/?" } # range + ORDER BY: "events for X since T"
    included_path { path = "/org/?" }      # org-scoped admin queries
    excluded_path { path = "/*" }
  }

  lifecycle {
    prevent_destroy = true
  }
}

# ---- Device-signing registry (post-IoT-cutover identity plane) ----
#
# device_slots  : one doc per enrolled phone — device_id -> active_kid/pending_kid
#                 (the slot state machine ingest and admin both read/write).
# device_keys   : one doc per key — kid -> public_key_jwk, status, expires_at, etc.
# device_config : operational config the phone reads via signed /v1/device-config
#                 (capture_enabled, command, OTA — the IoT-twin-desired replacement).
# pending_enrollments : phones awaiting manual approval (Case 2 field-claim).
#
# Partition keys match the code: slots by /device_id, keys by /kid, config by
# /device_id, pending by /kid. No default_ttl on any of these — device identity
# and config records must not silently expire.

resource "azurerm_cosmosdb_sql_container" "device_slots" {
  name                = "device_slots"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/device_id"]
}

resource "azurerm_cosmosdb_sql_container" "device_keys" {
  name                = "device_keys"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/kid"]
}

resource "azurerm_cosmosdb_sql_container" "device_config" {
  name                = "device_config"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/device_id"]
}

resource "azurerm_cosmosdb_sql_container" "pending_enrollments" {
  name                = "pending_enrollments"
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  database_name       = azurerm_cosmosdb_sql_database.main.name
  partition_key_paths = ["/kid"]
}

# Data-plane RBAC (Cosmos-specific, account-scoped — no subscription-level role
# rights needed): grant the validator's managed identity the built-in Cosmos DB
# Data Contributor role so it can write detections without an account key.
resource "azurerm_cosmosdb_sql_role_assignment" "validator_writer" {
  resource_group_name = data.azurerm_resource_group.rg.name
  account_name        = azurerm_cosmosdb_account.detections.name
  role_definition_id  = "${azurerm_cosmosdb_account.detections.id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002"
  principal_id        = azurerm_user_assigned_identity.ingest.principal_id
  scope               = azurerm_cosmosdb_account.detections.id
}
