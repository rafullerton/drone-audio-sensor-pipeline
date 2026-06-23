# Test-only components — what to leave behind in a production run

This is the authoritative list of pieces that exist for **testing / R&D only** and
must NOT ship in a production deployment. Production components are everything
not listed here.

**Convention:** test-only Container Apps are tagged **`tier = "test"`** in
Terraform (`tags = merge(var.tags, { tier = "test" })`). Find them in Azure with:

```bash
az resource list --tag tier=test -o table        # all test-tagged resources
```

Each test app is also **count-gated on an `*_enabled` flag**, so a production
deploy simply leaves the flag off (most already default off).

## Test-only components

| Component | What it is | Excluded from prod by | Tag |
|---|---|---|---|
| **`tak_receiver/`** (`drone-audio-tak-receiver`) | CoT **test receiver** — parses tak_publisher's CoT to Redis `cot_received` for the admin TAK tab. Transport diagnostic, not a real TAK server. | `tak_receiver_enabled = false` (+ set `tak_sink = drop`) | `tier=test` |
| **`simulator/`** (`drone-audio-simulator`) | Fake-phone fleet replaying baked clips — stress/load test rig. | `simulator_enabled = false` (default) | `tier=test` |
| **`webcam_bridge/`** (`drone-audio-webcam-bridge`) | Public-webcam → ingest feeder, **R&D test gear** (`origin=sim`). | `webcam_bridge_enabled = false` (default) | `tier=test` |
| **Admin "TAK" tab** (`/tak`) | View of `tak_receiver`'s received CoT. Diagnostic; benign with the receiver off (shows "no CoT"). | tied to `tak_receiver`; hide/remove the nav link + route for prod | — |
| **`gov_receiver/`** (`drone-audio-gov-receiver`) | **TEMPORARY** dual-path SAS/blob-vs-direct/Redis A/B latency harness for a gov zip feed; has a TF teardown reminder. | don't keep past the A/B; tear down per the reminder block | `tier=test` |
| **Baked sim audio** (`simulator/data/sim_clips/`, `sim_positives/`) | Replay + positive-injection test clips. | ship with the simulator only | — |
| **Bootstrap local admin** (`jwehlen@gmail.com`) | Test/bootstrap admin credential in the `users` Cosmos container (force-reset). | provision real operators; remove/disable the test account for prod | — |
| **Mock model modes** (`PRIMARY_MODE=mock`, `VALIDATOR_BACKEND=mock`) | No-TensorFlow stand-ins for local/dev. | prod uses real (`angels-envy` / `ganon-v4`) | — |

## NOT test (production components)

`ingest`, `ast_filter` (Silero voice gate — parallel sidecar; container renamed
`voice-filter` on next apply), `detector` (Angels Envy Triple Oak), `validator`
(GANON v6p), `resampler`, `archiver`, `tak_publisher` (sink → real TAK endpoint),
`admin` (the dashboard itself, minus the TAK tab), **`shaw_bridge`** (the live
Shaw/QST feeder — a real audio source), the `phone/` app, and the backing stores
(Redis C1, Cosmos serverless, Storage LRS, ACR, Log Analytics). **No IoT Hub** —
decommissioned 2026-06-20; the device-signing management plane rides ingest + Cosmos.

## Production deploy checklist (turn the test stuff off)

1. **Terraform vars:** `tak_receiver_enabled=false`, `simulator_enabled=false`,
   `webcam_bridge_enabled=false`. Set `tak_sink` to a real TAK endpoint (or
   `drop`) — NOT the test receiver.
2. **Models:** real, not mock (`DETECTOR_PRIMARY_MODE=real`/auto,
   `VALIDATOR_BACKEND=ganon-v4`).
3. **Admin:** remove the TAK-tab nav link/route (or accept it as benign with the
   receiver off); seed real operator accounts and remove the `jwehlen@gmail.com`
   bootstrap credential; keep `admin_require_auth=true`; set
   `ADMIN_DEVICES_SOURCE=registry`.
4. **Gov receiver:** tear down `drone-audio-gov-receiver` after the A/B per its
   TF reminder block. (No IoT Hub to provision — decommissioned 2026-06-20.)
5. **Verify:** `az resource list --tag tier=test` returns nothing in the prod RG.

> Keep this file current: any new test rig must be tagged `tier=test`, gated on an
> `*_enabled` flag, and listed here.
