# Shaw live-data bridge

> **⏹ Removed from the cloud 2026-07-02.** The upstream Argos/QST remote
> (`qst.project-argos.com`) is permanently down (DNS-dead), so the Container App
> was deleted. This code stays as the **pull-API feeder recipe**; archived Shaw
> audio in blob storage is a separate, healthy path (written by the archiver).

Pulls **live audio for the real Argos SH-series sensors** from the QST API and
feeds it into the Azure pipeline exactly like a phone would — so real Shaw audio
runs through the same detector → validator → TAK cascade as the simulated fleet.

```
QST API ──/api/stream/audio──▶ shaw_bridge ──┬─ 5s FLAC bursts ──HTTPS──▶ ingest ─▶ Redis audio_bursts ─▶ cascade
(real Argos SH sensors)                      └─ SoH ──POST /v1/soh──────▶ ingest (ARGOS-SH###, origin=argos)
```

This is the Azure analog of the GCP `scripts/argos_live_pull` path, but pulls
the **QST API directly** (Keycloak client-credentials → `/api/stream/audio`)
instead of Argos Pub/Sub + GCS — no GCP dependency. The audio is **real**, not
simulated; `origin=argos` keeps it distinct from the `sim` fleet (and gets the
30-day detection retention vs sim's 1h).

## Auth and identity (token-auth feeder)

shaw_bridge is a **bridge feeder**: it POSTs bursts under a gateway-prefix
**bearer token** (`ARGOS-SH*`), not a device signature. It is **exempt** from
ingest's signature enforce (the `ARGOS-SH*` prefix is **not** in
`INGEST_ENFORCE_SIGNED_PREFIXES`). There is no IoT Hub / DPS / device-twin
registration — those were decommissioned 2026-06-20. Device identity, site, and
origin are **server-stamped** at ingest via `INGEST_DEVICE_MAP`.

Device ids are `ARGOS-SH###` (the `SHAW` was dropped from the device id; "Shaw"
remains the **site** only).

## Run the bridge

```bash
cd shaw_bridge
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env     # fill in QST_* creds + SHAW_INGEST_URL (+ token)

# all SH stations from QST -> the deployed ingest:
SHAW_INGEST_URL=https://<ingest-fqdn>/v1/bursts \
    python -m shaw_bridge.main

# subset:
python -m shaw_bridge.main --stations SH002,SH006

# local smoke test with synthetic audio (no QST, no creds):
python -m shaw_bridge.main --mock-audio --ingest-url http://localhost:8080/v1/bursts
```

## How the pull works
Each station runs its own thread: pull a `WINDOW_SECONDS` window staying
`LAG_SECONDS` behind real time (QST clips land with some delay), chop into
5-second bursts, FLAC-encode, and POST to the ingest (same header/body contract
as the phone `AudioUploader`). SoH is synthesized per station (Argos sensors
don't report battery/RSSI) and POSTed to ingest's `/v1/soh` on the 60 s cadence.
Native rate is 8 kHz (`Scell` channel); set `SHAW_TARGET_RATE=16000` to upsample.

## Layout
```
src/shaw_bridge/
  config.py        QST + ingest + pull config
  qst.py           QST client: auth, source/station discovery, raw-PCM audio
  locations.py     33-station Shaw roster (public Argos positions)
  soh.py           per-station SoH synthesis
  ingest_client.py 5s FLAC bursts + SoH -> Azure ingest (phone contract, bearer token)
  bridge.py        per-station pull -> chop -> post + SoH loop
  main.py          discover stations, one thread each
  management.py    legacy IoT Hub client (unused since the 2026-06-20 hub decommission)
scripts/register_sensors.py   legacy IoT Hub registration (unused; identity now server-stamped)
```
