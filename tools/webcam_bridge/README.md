# webcam_bridge — public-webcam live-audio bridge

Pulls a **public live webcam with an audio track** (a YouTube live stream),
decodes its audio to **16 kHz mono**, chops it into **5-second FLAC bursts**, and
POSTs each to the Azure **ingest** tagged `origin=webcam` — the *identical* data
path a real phone uses. Downstream (Angels Envy detector → GANON validator → TAK
/ Cosmos, with the Silero voice gate scoring in parallel) treats a webcam burst
exactly like a phone burst.

This is the Shaw bridge pattern (`../shaw_bridge`) with the QST API swapped for
`yt-dlp | ffmpeg`. One thread per feed; a single Container App replica.

Like Shaw, webcam_bridge is a **token-auth feeder**: it POSTs bursts under a
gateway-prefix bearer token and is **exempt** from ingest's signature enforce
(its prefix is not in `INGEST_ENFORCE_SIGNED_PREFIXES`). There is no IoT Hub /
DPS / device-twin registration — those were decommissioned 2026-06-20. Device
identity, site, and origin are **server-stamped** at ingest via
`INGEST_DEVICE_MAP`.

## Feed roster

`src/webcam_bridge/feeds.py` maps each feed's **device id → (URL, lat, lon,
site)**. Shipped feed:

| Device id | Source | Position | Audio |
|---|---|---|---|
| `WEBCAM-PANAMA-FEEDER` | Cornell/Canopy Lodge "Panama Fruit Feeder" (YouTube `WtoxxHADnGk`) | 8.6038, -80.1237 | ✅ loud rainforest/birdsong (verified) |

The originally-requested SeeJH "Jackson Hole Town Square" cam (`1EiC9bvVGnk`) was
dropped — its audio channel is dead silent (~-90 dB), useless for detection. Add
more audio-bearing webcams by appending to `FEEDS`.

## How audio is acquired

`yt-dlp` fetches the live HLS segments and muxes mpegts to stdout; `ffmpeg`
(`-vn -ac 1 -ar 16000 -f s16le`) decodes, downmixes to mono, and resamples to
16 kHz. The bridge reads that raw PCM in exact 5 s chunks, encodes FLAC, and
posts it. Bursts are timestamped at wall-clock `now` (near-real-time). On stream
end/error the thread waits `WEBCAM_RECONNECT_DELAY_S` and reopens.

**Why yt-dlp fetches (not ffmpeg directly):** YouTube's signed segment URLs are
client/IP-bound and return **403** to ffmpeg's own requests; yt-dlp holds the
right player context. Two flags are required and set by default:
`--hls-use-mpegts` and `--extractor-args youtube:player_client=android_vr`
(`WEBCAM_YTDLP_CLIENT`) — the default `web`/`tv` clients hit PO-token segment
403s on many networks. Format selector defaults to `bestaudio/worst` (audio-only
if the feed has it, else the smallest muxed stream — no point pulling 1080p for
audio). Needs `yt-dlp` + `ffmpeg` on `PATH`.

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # needs ffmpeg + yt-dlp on PATH
PYTHONPATH=src WEBCAM_INGEST_URL=http://localhost:8080/v1/bursts \
  python -m webcam_bridge.main

# No network / tools? synthetic audio through the same pipeline:
PYTHONPATH=src WEBCAM_MOCK_AUDIO=true python -m webcam_bridge.main
```

Config is the `WEBCAM_*` env (see `.env.example`).

## Identity (server-stamped)

There is **no device registration step** — the IoT Hub was decommissioned
2026-06-20. The feed POSTs audio bursts under its gateway-prefix bearer token
(`origin=webcam`); ingest stamps the device id, site, and origin from
`INGEST_DEVICE_MAP`. (`scripts/register_sensors.py` and the `WEBCAM_MGMT_*` /
`management.py` IoT Hub path are legacy and unused.)

## Deploy

`infra/terraform/webcam_bridge.tf` — a no-ingress Container App, gated on
`webcam_bridge_enabled` (default `false`, staged off like the simulator).

```bash
ACR=droneaudioacrmchmr
az acr build -r $ACR -t webcam-bridge:v1 ../webcam_bridge   # from repo root: ./webcam_bridge
cd infra/terraform
terraform apply -var-file=mchmr.auto.tfvars \
  -var="webcam_bridge_enabled=true" \
  -var="webcam_bridge_image=$ACR.azurecr.us/webcam-bridge:v1"
```

The image is `lifecycle.ignore_changes`d (like the other services) — roll it out
of band with `az containerapp update -g BattleLabAFTAC -n drone-audio-webcam-bridge --image ...`.
