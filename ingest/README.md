# Audio ingest service

The data-plane entry point for real phones. Phones can't reach Redis directly
(VNet + cellular), so they POST 5-second FLAC bursts over HTTPS here, and this
service authenticates the device and `XADD`s the burst to the Redis
`audio_bursts` stream — **the same schema the simulator writes directly**. From
there the resampler, archiver, and detector consume it unchanged.

```
phone ──HTTPS POST /v1/bursts──▶ ingest ──XADD──▶ audio_bursts ─┬─ resampler ─▶ 8k
                                                                ├─ archiver  ─▶ blob
                                                                └─ detector
simulator ─────────────────────direct XADD────────────────────▶ (same stream)
```

## API

`POST /v1/bursts`
- **auth:** `Authorization: Bearer <token>` when `INGEST_AUTH_TOKEN` is set
- **headers:** `x-device-id` (required), `x-seq`, `x-captured-ms`,
  `x-sample-rate`, `x-duration-ms`, `x-codec`, `x-origin`, `x-site`, `x-lat`,
  `x-lon`, `x-session-id`
- **body:** FLAC (or raw PCM16) bytes
- **returns:** `202 {"id": "<stream-id>", "bytes": N}`

These match the phone `AudioUploader` contract exactly. `GET /healthz` and
`GET /readyz` (checks Redis) back container probes.

## Run locally

```bash
cd ingest
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
docker compose up -d redis            # or full stack: docker compose up -d

INGEST_REDIS_URL=redis://localhost:6379/0 python -m ingest.main   # serves :8080

# in another shell — post bursts like the phone does:
python scripts/post_test_burst.py --url http://localhost:8080/v1/bursts --count 3
```

Then confirm they're consumable downstream (e.g. the resampler's smoke test, or
`redis-cli XLEN audio_bursts`).

## Auth

A shared bearer token (`INGEST_AUTH_TOKEN`) gates writes; the phone presents it
as `Authorization: Bearer <ingestToken>` (pushed via IoT Hub twin config). Empty
token disables the check (dev only). A future iteration verifies the device
identity against IoT Hub / mTLS instead of a shared secret.

## Deploy (Azure)

Container image → Azure Container Apps (or AKS) with VNet integration so it can
reach Azure Cache for Redis privately, public HTTPS ingress for the phones, and
KEDA scale on HTTP concurrency. The phone's `ingestUrl` points at its FQDN.

## Layout
```
src/ingest/
  config.py      env config (INGEST_*)
  redis_sink.py  XADD to audio_bursts (simulator-compatible schema)
  app.py         FastAPI: POST /v1/bursts + health, bearer auth
  main.py        uvicorn entrypoint
scripts/post_test_burst.py   phone-emulating test client
```
