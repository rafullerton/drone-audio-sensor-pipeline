# Admin dashboard

The operator console (GCP `backend/admin` analog), showing live device state of
health and recent detections, with device
lifecycle actions. Data sources are pluggable so it renders locally against the
cascade's Redis output and runs in production against the Azure-native stores.
Deployed at **min_replicas=1** (2 vCPU / 4 GiB, max=1 for the in-memory Replay
job state) — no cold starts.

| Data | Local (dev) | Production |
|---|---|---|
| Detections | Redis `detections` stream | **Cosmos DB** (TTL'd) |
| Devices + state | derived from recent detections | **signing registry** (Cosmos `device_slots`/`device_keys` + signed SoH from Redis `sensors:soh`) |
| Lifecycle commands | logged | revoke key (`device_keys` status=revoked) / push signed `wipe` via `/v1/device-config` |

> **IoT Hub decommissioned (2026-06-20).** There is no IoT Hub, DPS, device twin,
> or C2D. The management plane is the device-signing flow ("Barrel Proof"): phones
> enroll an ES256 key, sign every burst (`X-Device-JWS`) + SoH (`/v1/soh`), and
> read config (`/v1/device-config`). The old `admin_iothub_connection_string`
> path is dead.

## Pages
- **`/` Status** — device cards (online/stale/offline by last-seen) + recent
  detections + the two pipeline latencies (Sensor→Detect, Data→Detect).
- **`/detections`** — browse + map; the Validator column shows **Phantom**
  (prod) / **Specter** (16k branch) via the `validator_label` filter.
- **`/availability`** — audio coverage across Live/Hot/Cool/Archive (from
  `audio_catalog`, tier age-derived — no blob walk).
- **`/sensors`** — audio liveness + signed SoH (battery/temp/charging/RSSI) +
  the Barrel Proof key stoplight (🟢 verified / 🔴 failed / 🟡 unsigned) + a
  per-row **SoH history** expander (Cosmos `soh_history`, 6 h→all-time,
  server-side downsampling past 3000 docs).
- **`/registered`** — the signing registry (`device_slots`/`device_keys`) with
  state-transition buttons (active / lost / revoked / wipe_requested).
  `wipe_requested` pushes a signed `wipe` via `/v1/device-config`. Token feeders
  auto-enrolled by the archiver render as `key_state=token`.
- **`/pending` Pending Phones** (admin-only) — field enrollments awaiting
  approval. Shows a kid-derived readback code to compare
  against the phone screen; **Approve** picks a site (+ optional name suffix)
  and binds the kid to the next free `<CODEWORD>-NNN`
  (never reuses an id that ever existed — checks slots, `audio_catalog`, Redis).
  `otp_incident` (clone/replay) rows are reject-only.
- **`/replay`** — on-demand GANON over a station's archived audio (bundled
  `ganon_v4_pkg`, background subprocess, streamed decisions).
- **`/pipeline`** — Redis-derived live status: per-group lag, Running
  (= registered consumers) + Idle per stage, stream depths vs caps, cost
  estimate, operator reports.
- **`/tak`** — CoT received by the test `tak_receiver` (transport diagnostic).
- **`/users`** — account management (Entra-sourced admins only may write).
- **`/api/detections`, `/api/devices`,
  `/api/sensors/{id}/soh?hours=N`** — JSON. **`/healthz`, `/readyz`**.

## Run locally

```bash
cd admin
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
docker compose up -d                      # redis
# with the cascade feeding the detections stream (or seed a few):
PYTHONPATH=src ADMIN_DETECTIONS_SOURCE=redis ADMIN_REDIS_URL=redis://localhost:6379/0 \
    python -m admin.main                  # http://localhost:8080
```

## Production config
```bash
ADMIN_DETECTIONS_SOURCE=cosmos
ADMIN_COSMOS_ENDPOINT=https://<acct>.documents.azure.us:443/
ADMIN_DEVICES_SOURCE=registry             # signing registry (Cosmos device_slots/device_keys + Redis sensors:soh)
ADMIN_REQUIRE_AUTH=true                    # Container Apps Easy Auth (Entra)
```
Cosmos read is passwordless via the app's managed identity (`AZURE_CLIENT_ID`).

## Auth
`ADMIN_REQUIRE_AUTH=true` (live). Two login paths → one identity: **Entra** Easy
Auth for org users and **local** username/password (Argon2id + signed session
cookie) for SCIF operators, authorized against the `users` Cosmos container
(`role` + `allowed_sites`, default-deny, site-RBAC on every view). Full runbook:
[docs/AUTH.md](../docs/AUTH.md).

## Layout
```
src/admin/
  config.py            env config (ADMIN_*)
  repos/detections.py  Redis-stream + Cosmos repos (+ factory)
  repos/devices.py     local-derived + signing-registry repos (+ factory)
  repos/sensors.py     SoH from Redis sensors:soh (signed /v1/soh) + key-validation
                       stoplight (verified/failed/unsigned) from sensors:keystate
  server.py            FastAPI: status/registered/pending pages, state POST, JSON APIs
  templates/  base, status, registered, pending (Jinja2)
  static/styles.css
  main.py
```
