# Argos GCP → Azure audio backfill

One-time (resumable) migration of historical **Argos 8 kHz WAV** clips from the
ENSCO GCS bucket into the Azure Blob **archive**, compressed to FLAC and indexed
the same way the live archiver indexes its hourly blobs.

```
GCS  gs://aftac-argos-dataflow-unzipped/ensco/SH/<station>/YYYY/MM/DD/HH/...wav
                      │  (read; ~64 KB 8 kHz/16-bit/mono clips + JSON sidecars)
                      ▼
   migrate_unit.py  — per (station, day): download clips → concat in capture
                      order → encode ONE FLAC (level 8) → upload to Azure
                      ▼
Azure  audio/prod/ARGOS-SHAW-<station>/YYYY/MM/DD/daily.flac        (tier: Cool*)
       audio/manifests/prod/ARGOS-SHAW-<station>/.../daily.manifest.json  (Cool, online)
       Cosmos  drone/audio_catalog  (one doc per segment; device_id partition)
       + blob index tags  origin/device/day/site/source  (Find-by-Tags, any tier)
```
\* `FLAC_TIER` configurable: `Cool` (online, cheap) · `Cold` · `Archive` (cheapest, offline) · `Hot`.

This reuses the exact storage + lookup scheme from docs/LLM_CONTEXT.md → **Audio archive —
storage & lookup**, so backfilled audio is queryable/available identically to
live audio (catalog query or age-derivation; no rehydration to find it).

## What each piece does

| File | Role |
|---|---|
| `enumerate_units.py` | Prints the work-list (`<station> <YYYY/MM/DD>` lines). Pure date×station product — instant, no GCS scan. Auto-discovers stations if `STATIONS` unset. |
| `migrate_unit.py` | Migrates ONE unit. **Idempotent**: skips if the segment is already in the catalog (re-run to resume / retry failures). `--force` overwrites. |
| `run.sh` | Enumerates → fans out `migrate_unit.py` across `PARALLEL` workers → prints an OK/SKIP/EMPTY/FAIL summary. |
| `backfill.env.example` | Destination creds + shape (segment size, tier). Copy to `backfill.env`. |

A "unit" = one station-day (`SEGMENT=daily`, default → one 24 h FLAC per station
per day) or one station-hour (`SEGMENT=hourly`). Daily collapses ~tens of
thousands of clips/day into a handful of objects — the object-count win. The
FLAC is the **concatenation of the clips that exist** (Argos records
intermittently); gaps are visible in the manifest's per-clip timestamps, not
padded with silence.

## Scale (measured) — run it in GCP

Argos SH stations record **~continuously**: a single station-day is ~**21k clips
≈ 1.3 GB** of WAV. Across the active stations over months, **SH is ~1–2 TB**. So:
- **Run it on a GCE VM** (option A) — free same-region reads + bandwidth make TB
  feasible; a laptop pull is not.
- A **daily** segment holds a full day in RAM per worker (~2.7 GB peak), so size
  the VM: `e2-standard-16` (64 GB) handles `PARALLEL=12`. On a smaller VM use
  `SEGMENT=hourly` (~57 MB/unit). `DOWNLOAD_THREADS` (default 32) parallelizes
  the per-unit clip downloads — the dominant cost at 21k clips/day.

## Where to run it — pick one

**A. GCE VM in a US region (recommended, cost-optimal).** Reads from the US
multi-region bucket are free (same continent), so you only pay GCP egress on the
**compressed FLAC** (~half the bytes). Needs a GCP project w/ billing + read
access to the bucket (the user's ADC or the `argos-bridge` SA key). Azure
ingress is free.
- ~`e2-standard-8`, attach a scratch disk, `pip install -r requirements.txt`,
  source `backfill.env`, `PARALLEL=16 ./run.sh <start> <end>`.

**B. Any box with both auths (simplest).** Local workstation or an Azure VM with
`gcloud auth application-default login` + the Azure creds in `backfill.env`.
Pays full WAV egress from GCS (fine for a modest SH subset / date range).

Either way the workers are stateless and idempotent, so you can stop/resize/kill
and just re-run; only un-catalogued units do work.

## Run

```bash
cd tools/argos_backfill
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
gcloud auth application-default login        # or export GOOGLE_APPLICATION_CREDENTIALS
cp backfill.env.example backfill.env && $EDITOR backfill.env
set -a; source backfill.env; set +a

# dry-ish probe: one station, one day
python migrate_unit.py --station SH000 --date 2026/04/13

# full range, 16 workers
PARALLEL=16 ./run.sh 2026/04/01 2026/06/06
```

## Cost (whole SH set is a fraction of the 2.13 TB bucket)

- **Egress** dominates: option A ships ~half the bytes (FLAC) vs option B (WAV).
  GCS→internet ≈ $0.11–0.12/GB; Azure ingress free.
- **Pull**: GCS GET ops ≈ $0.0004/1k (negligible); Nearline-tier clips add a
  small per-GB retrieval fee.
- **Store** (Azure Gov, LRS): Cool ≈ $0.015/GB·mo, Archive ≈ $0.002/GB·mo. Set
  `FLAC_TIER=Archive` for cheapest cold storage (offline — rehydrate to read the
  audio; the **catalog/manifests/tags stay online regardless**).

## Notes / guards

- **Data rights:** this copies ENSCO/Argos's bucket into the Azure tenant —
  confirm that's authorized before a bulk run.
- Re-running is safe; `--force` re-encodes + overwrites a unit.
- `device_id = ARGOS-SHAW-<station>` matches the Shaw-bridge naming **at the
  time of the backfill** — live ids were later renamed `ARGOS-SH###` ("SHAW"
  dropped from the data-plane id, 2026-06-20), so a full device timeline spans
  both prefixes in the catalog.
- Scope tightly first (`STATIONS=` + a short date range) to validate before the
  full sweep.
