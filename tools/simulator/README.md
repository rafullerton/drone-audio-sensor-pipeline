# Drone sensor fleet simulator

> **⏹ Cloud app disabled 2026-07-02** (`simulator_enabled=false`, app deleted;
> images stay in ACR). Re-enable with a targeted apply for load tests — see
> `docs/STRESS_TEST_1K.md`. Everything below still applies locally and on
> re-enable.

Simulates a fleet of sensor phones for the Azure build. The fleet is
**BLANTONS-###** at the **Buffalo Trace** distillery (lat 38.2009, lon -84.8731),
and it behaves exactly like real phones over the signed data plane:

- **Management plane → local stub (`SIM_MGMT_MODE=local`).** There is no IoT
  Hub. Signing keys use a **status-learn** model: each device learns its key
  expiry from `/v1/enrollment/status` instead of force-rotating on boot. No
  audio ever crosses this plane.
- **Data plane → ingest (signed HTTPS) → Redis Streams.** With `SIM_SIGNED=1`
  each device signs **both** its 5-second FLAC bursts and its SoH exactly like a
  real phone (ES256 compact JWS via the data plane), then the burst is `XADD`ed
  to a length-trimmed stream. Memory-only: no persistence, no audio at rest. The
  `origin` tag is `sim` (archive-skipped).

The detector (built later) reads the Redis stream through a consumer group,
decodes the FLAC in memory, runs inference, and discards. `scripts/
consumer_smoketest.py` stands in for it today and proves the contract.

> **History — IoT Hub decommissioned (2026-06-20).** Both Azure IoT hubs were
> deleted. The simulator no longer registers IoT identities or honors C2D
> commands; everything runs over the signed data plane. The
> `scripts/provision_iothub.sh` / `teardown_iothub.sh` helpers are legacy.

```
phones (sim) ──signed /v1/soh──▶ management stub (SoH, status-learn keys)
      │
      └──signed HTTPS burst──▶ ingest ──Redis XADD──▶ audio_bursts ──consumer group──▶ detector
```

## Quick start (local, no Azure)

Runs the full data plane against a local Redis. Management runs in `local`
stub mode (`SIM_MGMT_MODE=local`), so **no cloud is required** to see it work.

```bash
cd simulator
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

docker compose up -d                      # local memory-only Redis on :6379

# terminal 1 — run the fleet (synthetic audio, one drone per cycle)
python -m dronesim.main --fleet-size 10 --cadence 5 --drone-mode round_robin \
    --redis-url redis://localhost:6379/0

# terminal 2 — act as the detector: pull + decode 5 bursts
python scripts/consumer_smoketest.py --redis-url redis://localhost:6379 --count 5
```

You should see the consumer decode FLAC bursts (correct sample rate, ~5 s,
non-trivial RMS on the drone bursts).

## Against Azure (signed ingest + Azure Cache for Redis)

The fleet talks only to the **ingest service** over signed HTTPS — there is no
IoT Hub anymore.

1. **Signed data plane** — point the fleet at the ingest endpoint and sign like
   real phones (status-learn keys, no force-rotate on boot):

   ```bash
   export SIM_SIGNED=1 SIM_MGMT_MODE=local
   export SIM_INGEST_URL='https://ingest.example.us/v1/bursts'
   ```

2. **Redis** — if you also want to inspect the stream directly, point at Azure
   Cache for Redis (TLS 6380, primary key):

   ```bash
   export SIM_REDIS_URL='rediss://:<PRIMARY_KEY>@<name>.redis.cache.usgovcloudapi.net:6380/0'
   ```

3. **Run** the Buffalo Trace fleet:

   ```bash
   python -m dronesim.main --fleet-size 10
   ```

   Bursts arrive at ingest signed with `X-Device-JWS`; SoH is posted to
   `/v1/soh`. Per-device sample-clip overrides are supported via
   `SIM_AUDIO_SAMPLE_CLIP_DIR_OVERRIDES` (JSON `{device_id: dir}`) — e.g.
   `BLANTONS-002` can stream `/app/data/sim_shaw_empty_4h`.

## Driving a real detector

Synthetic buzz exercises the pipeline but won't reliably trip a trained
classifier. Point at real drone recordings to get true positives:

```bash
python -m dronesim.main --real-clips /path/to/drone_wavs --drone-mode round_robin
```

`--drone-mode all_noise` is the negative control (false-positive rate);
`--drone-mode all_drone` saturates the detector for load testing.

## Ground truth

Every cycle appends one line per burst to `ground_truth.jsonl`
(`ts`, `cycle`, `device_id`, `label`) so detector output can be scored against
exactly what was emitted.

## Configuration

All knobs are env vars (prefix `SIM_`) with CLI overrides — see
[.env.example](.env.example) and `python -m dronesim.main --help`.

## Layout

```
src/dronesim/
  config.py       env/CLI configuration
  fixtures.py     fleet geometry (BLANTONS-### @ Buffalo Trace)
  audio.py        synthetic/real audio + in-memory FLAC encode/decode
  dataplane.py    Redis Streams producer (direct-write path)
  ingest_plane.py signed HTTPS burst/SoH producer (the production data plane)
  signing.py      ES256 compact JWS signing + status-learn key model
  management.py   local stub (the management plane; IoT client is legacy)
  device.py       one phone = management + signed data plane
  fleet.py        orchestrates N devices + burst scheduling + ground truth
  main.py         CLI entrypoint
scripts/
  provision_iothub.sh / teardown_iothub.sh   legacy (IoT Hub decommissioned)
  consumer_smoketest.py                       stand-in detector / contract check
```
