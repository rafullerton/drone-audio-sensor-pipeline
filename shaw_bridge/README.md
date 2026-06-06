# Shaw live-data bridge

Pulls **live audio for the real Argos SH-series sensors** from the QST API and
feeds it into the Azure pipeline exactly like a phone would — so real Shaw audio
runs through the same detector → validator → TAK cascade as the simulated fleet.

```
QST API ──/api/stream/audio──▶ shaw_bridge ──┬─ 5s FLAC bursts ──HTTPS──▶ ingest ─▶ Redis audio_bursts ─▶ cascade
(real Argos SH sensors)                      └─ SoH telemetry ──────────▶ IoT Hub (ARGOS-SHAW-SH###, origin=argos)
```

This is the Azure analog of the GCP `scripts/argos_live_pull` path, but pulls
the **QST API directly** (Keycloak client-credentials → `/api/stream/audio`)
instead of Argos Pub/Sub + GCS — no GCP dependency. The audio is **real**, not
simulated; `origin=argos` keeps it distinct from the `sim` fleet (and gets the
30-day detection retention vs sim's 1h).

## Register the sensors in IoT Hub (real devices)

```bash
az login                                    # Azure Government
python scripts/register_sensors.py --hub <HUB> --resource-group BattleLabAFTAC
# or, without QST, from the bundled 33-station roster:
python scripts/register_sensors.py --hub <HUB> --roster
```

Creates `ARGOS-SHAW-SH###` device identities, tags each twin `origin=argos`, and
writes `.devices/<id>.conn`. List them:
`az iot hub query --hub-name <HUB> --query-command "SELECT deviceId FROM devices WHERE tags.origin='argos'"`.

## Run the bridge

```bash
cd shaw_bridge
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env     # fill in QST_* creds + SHAW_INGEST_URL (+ token)

# all SH stations from QST -> the deployed ingest:
SHAW_INGEST_URL=https://<ingest-fqdn>/v1/bursts SHAW_MGMT_MODE=iothub \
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
don't report battery/RSSI) and sent to IoT Hub on the 60 s cadence. Native rate
is 8 kHz (`Scell` channel); set `SHAW_TARGET_RATE=16000` to upsample.

## Layout
```
src/shaw_bridge/
  config.py        QST + ingest + IoT Hub + pull config
  qst.py           QST client: auth, source/station discovery, raw-PCM audio
  locations.py     33-station Shaw roster (public Argos positions)
  soh.py           per-station SoH synthesis
  ingest_client.py 5s FLAC bursts -> Azure ingest (phone contract)
  management.py     IoT Hub device client (telemetry + commands) + local stub
  bridge.py        per-station pull -> chop -> post + telemetry loop
  main.py          discover stations, one thread each
scripts/register_sensors.py   register SH sensors in IoT Hub (origin=argos)
```
