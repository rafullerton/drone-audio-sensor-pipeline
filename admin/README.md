# Admin dashboard

The operator console (GCP `backend/admin` analog). A scale-to-zero web app
showing live device state of health and recent detections, with device
lifecycle actions. Data sources are pluggable so it renders locally against the
cascade's Redis output and runs in production against the Azure-native stores.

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
  detections table (AE peak, Kilo correlation, model).
- **`/registered`** — device table (from the signing registry) with
  state-transition buttons (active / lost / revoked / wipe_requested).
  `wipe_requested` pushes a signed `wipe` command via `/v1/device-config`; the
  others mark the active `device_keys` row (e.g. status=revoked). Recover by
  re-enrolling with a fresh OTP.
- **`/pending` Pending Phones** (admin-only) — phones that registered without a
  valid OTP (field claim / anomaly). Shows a kid-derived readback code to compare
  against the phone screen; **Approve** binds the kid to an operator-assigned
  `device_id` (writes the active `device_keys` + `device_slots`) or **Reject**.
  `otp_incident` (clone/replay) rows are reject-only.
- **`/api/detections`, `/api/devices`** — JSON. **`/healthz`, `/readyz`**.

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
The Terraform deploys this as a **scale-to-zero** Container App (min replicas 0).

## Auth
`ADMIN_REQUIRE_AUTH=true` requires an Entra-authenticated caller (Container Apps
Easy Auth sets `X-MS-CLIENT-PRINCIPAL-NAME`, used for the audit log). False = R&D
open, caller logged as `anonymous`.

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
