# Audio ingest service

The data-plane entry point for real phones **and the device-signing ("Barrel
Proof") management plane**. Phones can't reach Redis directly (VNet + cellular),
so they POST 5-second FLAC bursts over HTTPS here, and this service
authenticates the device and `XADD`s the burst to the Redis `audio_bursts`
stream — **the same schema the simulator writes directly**. From there the
resampler, archiver, and detector consume it unchanged. The same service also
hosts SoH upload, device-config polling, and enrollment/key-rotation — the
replacement for the decommissioned IoT Hub (deleted 2026-06-20: no IoT Hub, DPS,
device twins, or C2D anywhere).

```
phone ──HTTPS POST /v1/bursts──▶ ingest ──XADD──▶ audio_bursts ─┬─ resampler ─▶ 8k
                                                                ├─ archiver  ─▶ blob
                                                                └─ detector
simulator ─────────────────────direct XADD────────────────────▶ (same stream)
```

## API

### Data plane

`POST /v1/bursts`
- **auth:** per-origin (see [Auth](#auth)). Either a device-signed
  `X-Device-JWS` header (ES256 compact JWS; `audio_sha256` binds the FLAC/PCM
  body) verified against the Cosmos registry, or `Authorization: Bearer <token>`
  for token-auth feeders.
- **headers:** `x-device-id` (required), `x-seq`, `x-captured-ms`,
  `x-sample-rate`, `x-duration-ms`, `x-codec`, `x-origin`, `x-site`, `x-lat`,
  `x-lon`, `x-session-id`
- **body:** FLAC (or raw PCM16) bytes
- **returns:** `202 {"id": "<stream-id>", "bytes": N}`

Signature verification is followed by an atomic Lua replay/dedup check
(revoked-kid + msgid + per-`(device, boot)` sequence window) before the `XADD`.

### Management plane (device-signed; the IoT Hub replacement)

- `POST /v1/soh` — verify a device-signed SoH JWS → Redis `sensors:soh` (the
  IoT-twin-SoH replacement).
- `POST /v1/device-config` — returns an **Azure-signed** operational config
  (`capture_enabled`, `soh_interval_s`, `config_version`, `key_expires_at`,
  optional OTA descriptor + remote command). The IoT-twin-desired + C2D + OTA
  replacement.
- `POST /v1/enrollment/{challenge,register,status,rotate}` — device enrollment +
  key rotation: challenge, OTP redeem/auto-accept (or pending), Azure-signed
  status, and key rotate.

These match the phone `AudioUploader` / management-client contract exactly.
`GET /healthz` and `GET /readyz` (checks Redis) back container probes.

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

Auth is **per-origin**, not a single global gate:

- **Device-signed origins.** `INGEST_ENFORCE_SIGNED_PREFIXES` (live:
  `GRANITE-,IRONWOOD-,COOPER-,MESO-,BENCH-` — all phone site codewords)
  lists device-id prefixes that **must** carry a valid `X-Device-JWS` signature —
  `401` otherwise. A validly signed device **skips the bearer-token gate**
  entirely (the signature is the auth). Signatures are verified against the
  Cosmos registry
  (`device_keys` / `device_slots`). `INGEST_VERIFY_SIGNATURE=1` enables
  verification; `INGEST_REQUIRE_SIGNATURE=0` keeps the **global** require off so
  per-origin enforce is what's used.
- **Token-auth feeders.** Bridge/feeder origins (`ARGOS-SH*` Shaw, webcam,
  `GOV-*`) are **exempt** from signature enforce (not in
  `INGEST_ENFORCE_SIGNED_PREFIXES`) and keep using bearer tokens. Per-device
  tokens come from `INGEST_AUTH_TOKENS` (JSON `{token: owner}`); an owner of
  `PREFIX-*` scopes a single gateway token to a fleet's device ids. Empty
  config disables the check (dev only).

Cosmos registry / signing env: `INGEST_COSMOS_ENDPOINT`,
`INGEST_MANAGED_IDENTITY_CLIENT_ID`, `INGEST_ENROLLMENT_ENABLED`,
`INGEST_AZURE_SIGNING_KEY_PEM` (secret), `INGEST_KEY_TTL_S`, `INGEST_DEVICE_MAP`.

## Deploy (Azure)

Container image → Azure Container Apps (or AKS) with VNet integration so it can
reach Azure Cache for Redis and Cosmos privately, public HTTPS ingress for the
phones, and KEDA scale on HTTP concurrency. The phone's `ingestUrl` points at its
FQDN.

## Layout
```
src/ingest/
  config.py      env config (INGEST_*)
  redis_sink.py  XADD to audio_bursts (simulator-compatible schema)
  app.py         FastAPI: /v1/bursts + /v1/soh + /v1/device-config +
                 /v1/enrollment/* + health; per-origin signature/bearer auth
  main.py        uvicorn entrypoint
scripts/post_test_burst.py   phone-emulating test client
```
