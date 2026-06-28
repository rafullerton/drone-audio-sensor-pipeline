# Device registry sync

Scheduled **Azure Container Apps Job** that keeps the Cosmos `devices` registry —
the canonical per-sensor record (`device_id`, site, lat/lon, origin) that QST
reads for **authoritative sensor coordinates** — in step with the live fleet. It
runs on a cron (default every 10 min), reconciles the heartbeat into the
registry, and exits.

A Job (not an always-on app) because it's periodic batch work: one run per
trigger, off the hot path, independent of any service's lifecycle. (The admin
app would otherwise be the natural host, but it scales to zero — a timer there
wouldn't run when the UI is idle.)

## Two writers, one container

The `devices` container has two sources, distinguished by a `source` field:

| Layer | Writer | Owns |
|---|---|---|
| **Curated** | `scripts/seed_device_registry.py` (run on deploy) | Precise, named coords for the fixed rosters — ARGOS/Shaw (`source="shaw_roster"`) and webcam (`source="webcam_roster"`) |
| **Auto** | **this job** (`source="heartbeat"`) | Everything that heartbeats — phones, and anything not in a roster — discovered and kept current from the live data |

Precedence (`reconcile.plan_upserts`), so authored data is never clobbered:

- `origin` in `SKIP_ORIGINS` (default `sim`) → **never registered** — the sim /
  load-test fleet is ephemeral (mirrors the archiver's `SKIP_ORIGINS`).
- New device → created (`source="heartbeat"`).
- `locked: true` doc → never touched.
- Curated doc (`source` ≠ `heartbeat`, including missing) → only the **empty**
  fields are filled from the heartbeat; values the curator set stay.
- Heartbeat-managed doc → tracks the heartbeat, but an **empty** heartbeat field
  never nulls a known value (a coordless burst keeps the stored coords).

Steady state writes nothing — only new devices and genuine changes upsert.

## Flow

```
sensors:audio (heartbeat) ──HGETALL──┐
                                     ├─ plan_upserts (diff) ─▶ Cosmos `devices` (upsert on change)
Cosmos `devices` (existing) ──query──┘
```

## Config (env, `REGISTRY_SYNC_*`)

| Var | Default | |
|---|---|---|
| `REGISTRY_SYNC_REDIS_URL` | `redis://localhost:6379/0` | heartbeat source |
| `REGISTRY_SYNC_HEARTBEAT_HASH` | `sensors:audio` | |
| `REGISTRY_SYNC_COSMOS_ENDPOINT` | — (required) | |
| `REGISTRY_SYNC_COSMOS_DATABASE` | `drone` | |
| `REGISTRY_SYNC_DEVICES_CONTAINER` | `devices` | |
| `REGISTRY_SYNC_SKIP_ORIGINS` | `sim` | comma-separated origins to never register |

Passwordless via the shared managed identity (`DefaultAzureCredential` +
`AZURE_CLIENT_ID`), same as the other services.

## Deploy

The job is `azurerm_container_app_job.device_registry_sync` in
`infra/terraform/device_registry_sync.tf` (cron `var.device_registry_sync_cron`,
image `var.device_registry_sync_image` with a placeholder fallback). Same
per-service flow as the rest:

```bash
# 1. create the `devices` container + the job (placeholder image first)
cd infra/terraform && terraform apply

# 2. build + push the image, then point the job at it
az acr build -r <acr> -t device-registry-sync:<tag> device_registry_sync/
terraform apply -var device_registry_sync_image=<acr>.azurecr.us/device-registry-sync:<tag>

# 3. (optional) lay down the curated roster coords once
COSMOS_ENDPOINT=<endpoint> python scripts/seed_device_registry.py
```

## Operate

```bash
# run now (don't wait for the cron)
az containerapp job start -n drone-device-registry-sync -g <rg>

# recent executions + status
az containerapp job execution list -n drone-device-registry-sync -g <rg> -o table

# change the cadence
terraform apply -var device_registry_sync_cron="*/30 * * * *"
```

Each run logs `device_registry_sync: live=N existing=N upserted=N`; logs flow to
the Container App Environment's Log Analytics.

## Local

The reconcile planner is pure, so the tests need no Azure:

```bash
cd device_registry_sync
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
PYTHONPATH=src python -m pytest tests/

# a full pass needs a reachable Redis + Cosmos (live or emulator):
REGISTRY_SYNC_REDIS_URL=redis://localhost:6379/0 \
REGISTRY_SYNC_COSMOS_ENDPOINT=<endpoint> \
PYTHONPATH=src python -m device_registry_sync.main
```

## Layout

```
src/device_registry_sync/
  config.py      env config (REGISTRY_SYNC_*)
  reconcile.py   plan_upserts — pure diff + precedence (the testable core)
  main.py        one pass: read heartbeat + registry -> plan -> upsert -> exit
tests/test_reconcile.py   planner: create / track / curated / locked / sim-skip
```
