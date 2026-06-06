# Admin dashboard

The operator console (GCP `backend/admin` analog). A scale-to-zero web app
showing live device state of health and recent detections, with device
lifecycle actions. Data sources are pluggable so it renders locally against the
cascade's Redis output and runs in production against the Azure-native stores.

| Data | Local (dev) | Production |
|---|---|---|
| Detections | Redis `detections` stream | **Cosmos DB** (TTL'd) |
| Devices + state | derived from recent detections | **IoT Hub** twins |
| Lifecycle commands | logged | **IoT Hub** direct methods / twin desired |

## Pages
- **`/` Status** — device cards (online/stale/offline by last-seen) + recent
  detections table (AE peak, Ganon correlation, model).
- **`/registered`** — device table with state-transition buttons (active / lost
  / revoked / wipe_requested). `wipe_requested` invokes the IoT Hub `wipe`
  method; others patch the twin desired `state`.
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
ADMIN_DEVICES_SOURCE=iothub               # + ADMIN_IOTHUB_CONNECTION_STRING (service)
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
  repos/devices.py     local-derived + IoT Hub repos (+ factory)
  server.py            FastAPI: status/registered pages, state POST, JSON APIs
  templates/  base, status, registered (Jinja2)
  static/styles.css
  main.py
```
