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

`POST /v1/mag`
- **auth:** same per-origin rule as `/v1/bursts`.
- **headers:** `x-device-id`, `x-seq`, `x-captured-ms`, `x-sample-rate`,
  `x-duration-ms`, `x-codec`
- **body:** one magnetometer frame, stored **VERBATIM**. Two permanent codecs:
  `mag-i16-flac` (planar) and `mag-i16-gz` (interleaved — the runtime fallback a
  handset emits when its MediaCodec FLAC encoder faults, so a bad encoder ships
  gz indefinitely). Dispatch on `codec`; never sniff content.
- **returns:** `202 {"path", "bytes", "stored", "device_id", "monitor_id",
  "samples", "verified", "anomalies"}`

The body is **never transcoded** — the signed manifest is bound to it by hash, so
re-encoding would end its provenance at the ingest boundary. The manifest is
written as a `.json` sidecar beside it because **the body alone is undecodable**:
a reader needs `codec`, `layout`, `samples` (PER AXIS; total int16 = samples×3),
`scale`, and above all `sample_rate` — a `mag-i16-flac` header may DECLARE 8000
when the truth is 50, i.e. wrong by 160×.

Frames are filed under the **SENSOR**, not the reporting monitor: a Gauger is
bolted to a gov station and measures *that station's* environment, so BENCH-043's
frames belong to GW0F4. Precedence is `sensors:pairing` (co-location) → `KNOWN_KIT`
→ the monitor's own id. There is **no Redis ring** — ~7.6 KB × 25 frames/min is
not worth buffering, and the archiver could not drain it anyway (its decoder is
int16 *mono* and would collapse x/y/z).

    mag/<SENSOR>/<YYYY>/<MM>/<DD>/<HH>-<MMSS>.flac|.gz   body, verbatim
    mag/<SENSOR>/<YYYY>/<MM>/<DD>/<HH>-<MMSS>.json       signed manifest

#### Magnetometer anomaly detection (Cosmos only)

A ferrous mass passing a station perturbs the local field. After the blob write
`/v1/mag` subtracts a rolling-median baseline, and each contiguous run above the
noise floor becomes one event in the Cosmos **`mag_anomalies`** container —
sensor, time, duration, peak, azimuth. Nothing is written to Redis or to a blob
of its own; the waveform is already durable under `mag/`.

Runs off the event loop and **best-effort**: the device holds frames in memory
with no spool and no retry, so a detector fault must never cost the frame.
numpy/soundfile are imported lazily, so a missing analysis dependency disables
detection rather than the fleet's front door.

Three gates reject frames that look healthy but aren't — **railed** (samples at
the int16 limit; this reads as a perfectly quiet site because a constant signal
has zero residual), **frozen** (an axis that never moves one count), and
**gapped** (samples not evenly spaced across `duration_ms`, so time and duration
would be fiction). A large offset is NOT a fault: hard-iron distortion puts real
sensors well above Earth's 25–65 µT and they must keep detecting.

Azimuth is **magnetic**, not true — no declination model, and a wrong correction
is worse than a labelled raw one. A dipole gives an **axis**, not a direction, so
both ends are carried and `ambiguous` is always true.

Tunables (all `INGEST_`-prefixed): `MAG_ANOMALY_ENABLED`,
`MAG_ANOMALY_THRESHOLD_UT` (default 1.5), `MAG_ANOMALY_BASELINE_S` (10),
`MAG_ANOMALY_MIN_EVENT_MS` (100), `COSMOS_MAG_ANOMALIES_CONTAINER`.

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
