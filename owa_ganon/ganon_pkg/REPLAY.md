# Archive replay through GANON

Two tools for running historical archived audio through GANON and keeping the
audio catalog's tier view honest.

## `ganon_replay.py` — replay a device/window through GANON
Locates a device's hourly FLAC blobs for a window via the `audio_catalog` Cosmos
index, decodes them to **8 kHz WAV**, and runs the warm in-process
`GanonDetector` over each hour, emitting **every GANON decision**.

```bash
# recent window (Hot/Cool) — processes immediately
ganon_replay.py --device ARGOS-SHAW-SH006 --start 2026-05-20T00:00Z --hours 24 --out ./out

# random device + past 24h, no prompt
ganon_replay.py --random --hours 24 --out ./out --yes

# older window: first pass rehydrates Archive blobs, second pass finishes them
ganon_replay.py --device ... --start ... --hours 24 --out ./out            # kicks off rehydrate
#   ... wait ~15 h (Standard) or ~1 h (--priority high) ...
ganon_replay.py --device ... --start ... --hours 24 --out ./out --process-pending
```

Behavior:
- **No cache.** Each run pulls fresh. Instead of a hard cap there's a **pre-flight
  warning** — it lists blob tiers *for free* (no rehydration) and prints how many
  GB are in Archive, the estimated rehydrate cost, and the latency, then asks to
  proceed (`--yes` to skip).
- **Archive-tier blobs** are rehydrated with `Set Blob Tier -> Cool`
  (`--priority standard|high`) and processed on a `--process-pending` re-run.
  Hot/Cool blobs process right away.
- **Output** in `--out/`: the `*.8000.wav` files (his deliverable), `decisions.jsonl`
  (one row per GANON fire: correlation, prob_tp, freq band, time), and
  `ganon_trace.log` (the full per-chunk accept/reject/harmonic/filter trace).
- **`--pipeline`** is a scaffold (errors out today). When wired, it would inject
  the 8 kHz audio into the live ingest stream as device **`GANON-TEST-SENSOR`**
  → AE → gate → GANON validator, instead of the direct sweep.

## `catalog_tier_scan.py` — daily tier reconciliation
The catalog derives online-vs-Archive from blob age, which is wrong for blobs the
replay rehydrated (and any lifecycle exception). This scan reads each blob's
**actual** access tier via one `list_blobs` pass (free, no rehydration) and
patches `access_tier` + `tier_checked_ms` onto the catalog docs. Run daily.

```bash
catalog_tier_scan.py --prefix prod/            # reconcile all prod blobs
catalog_tier_scan.py --device ARGOS-SHAW-SH006 --dry-run
```

## Auth & dependencies
- **Auth:** `DefaultAzureCredential` — managed identity in-cluster, or `az login`
  locally. Needs **Cosmos data-plane** role (Built-in Data Reader for replay;
  Data Contributor for the scan's patches) and **Storage Blob Data** role
  (Reader to read; Contributor to set tier / rehydrate).
- **Pip (beyond GANON's own):** `azure-cosmos azure-storage-blob azure-identity soundfile`
- Reuses ganon-v4's `flac_source.decode_flac_bytes` (FLAC→8 kHz) and the warm
  `GanonDetector` from `ganon_cli_v4.py`. Detection science is unchanged;
  `GANON_MATCH_DTYPE=float64` reproduces original numerics.
