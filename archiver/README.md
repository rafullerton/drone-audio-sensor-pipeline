# Hourly audio archiver

Second consumer of the Redis `audio_bursts` stream (own consumer group, so it
never competes with the detector). Batches **one hour of audio per device** into
a single FLAC blob + JSON manifest and writes them to Azure Blob Storage under a
provenance prefix:

```
audio/sim/<device>/<YYYY>/<MM>/<DD>/<HH>.flac        + .manifest.json
audio/prod/<device>/<YYYY>/<MM>/<DD>/<HH>.flac       + .manifest.json
```

Hourly batching (not one blob per 5s burst) is the call that keeps storage
transaction cost negligible — ~2.6M blobs/yr vs ~1.9B. The `sim/` vs `prod/`
split lets the Terraform lifecycle give simulator data a cheap, self-deleting
policy (Cold → delete at ~48h) distinct from real audio (Hot → Cool → Archive).

```
producers ──XADD──▶ audio_bursts ─┬─ group "detector"  ─▶ detector (memory only)
                                   ├─ group "resampler" ─▶ audio_bursts_8k
                                   ├─ group "ast"        ─▶ voice gate ─▶ voice:<msg_id> verdict (TTL)
                                   └─ group "archiver"  ─▶ THIS ─▶ Azure Blob
```

The voice gate (Silero VAD) is a **parallel** consumer of `audio_bursts`, not a
relay ahead of the detector. It writes a per-burst verdict to `voice:<msg_id>`
(keyed by the stream entry id). At **flush**, this archiver joins that verdict by
stream id and **strips a voice burst** from the blob unless a confirmed detection
landed within ±`VOICE_SUPPRESSION_SECONDS` (60s) on that device — that's where
PII (human speech) is removed. A burst with no verdict at flush is fail-closed
(treated as voice) per `ARCHIVER_VOICE_FAIL_CLOSED`.

Also at flush: origins in `ARCHIVER_SKIP_ORIGINS` (default incl. `sim`) are
acked and **never archived**; origins in `AUTO_ENROLL_ORIGINS` (default `gov`)
are registered into `device_slots` as keyless token slots so they show on the
admin Registered tab. Manifests are written under a separate `manifests/`
prefix with their own lifecycle rule (Cool, never archived) so per-hour
metadata stays online; the Cosmos `audio_catalog` gets one doc per hourly blob.

## Local end-to-end (no Azure account)

Uses Azurite (Storage emulator) + Redis in docker. Short window so buckets flush
in seconds instead of an hour.

```bash
cd archiver
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
docker compose up -d                      # redis + azurite

AZURITE='DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;'

# run the simulator (separate checkout) against the same redis, then:
PYTHONPATH=src python -m archiver.main \
    --redis-url redis://localhost:6379/0 \
    --connection-string "$AZURITE" --container audio --window-seconds 8

# prove the layout:
PYTHONPATH=src python scripts/verify_blobs.py --connection-string "$AZURITE" --container audio
```

## Against Azure

Deploy `infra/terraform` (storage account + lifecycle), then:

```bash
export ARCHIVER_BLOB_ACCOUNT_URL="https://<acct>.blob.core.usgovcloudapi.net/"
export ARCHIVER_BLOB_CONTAINER=audio
PYTHONPATH=src python -m archiver.main --redis-url "$SIM_REDIS_URL"
```

Auth uses `DefaultAzureCredential` (managed identity) when an account URL is set,
or a connection string if provided. Default window is **3600s (1 hour)**.

## Layout
```
src/archiver/
  config.py      env/CLI config (ARCHIVER_*)
  consumer.py    redis stream consumer group -> Burst
  batcher.py     per-device hour bucketing + flush timing
  packager.py    concat an hour of bursts -> one FLAC + manifest
  blobstore.py   Azure Blob writer (sim/prod prefix, upload tier)
  main.py        loop: read -> batch -> flush(package+upload+ack)
scripts/verify_blobs.py   list blobs to prove prefix/tier layout
```
