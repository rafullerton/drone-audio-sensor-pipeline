# Drone sensor fleet simulator

Simulates a fleet of sensor phones for the Azure build, with the two planes
deliberately split:

- **Management plane → Azure IoT Hub.** Each simulated device is an IoT Hub
  device identity. It sends state-of-health telemetry and honors
  cloud-to-device commands (`wipe`, `set_state`, `reboot`). No audio ever
  crosses this plane.
- **Data plane → Redis Streams.** Each device encodes a 5-second, 16 kHz mono
  audio burst as FLAC and `XADD`s it to a length-trimmed stream. Memory-only:
  no persistence, no audio at rest.

The detector (built later) reads the Redis stream through a consumer group,
decodes the FLAC in memory, runs inference, and discards. `scripts/
consumer_smoketest.py` stands in for it today and proves the contract.

```
phones (sim) ──IoT Hub──▶ management (identity, SoH, commands)
      │
      └──Redis XADD──▶ audio_bursts stream ──consumer group──▶ detector
```

## Quick start (local, no Azure)

Runs the full data plane against a local Redis. Management runs in `local`
stub mode, so **no IoT Hub is required** to see it work.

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

## Against Azure (real IoT Hub + Azure Cache for Redis)

1. **Management plane** — create a hub and register the fleet:

   ```bash
   az login                               # Azure Government
   az extension add --name azure-iot
   FLEET=10 ./scripts/provision_iothub.sh # writes .devices/<id>.conn per device
   ```

2. **Data plane** — point at Azure Cache for Redis (TLS 6380, primary key):

   ```bash
   export SIM_REDIS_URL='rediss://:<PRIMARY_KEY>@<name>.redis.cache.usgovcloudapi.net:6380/0'
   ```

3. **Run** in IoT Hub mode:

   ```bash
   export SIM_MGMT_MODE=iothub SIM_MGMT_CONN_DIR=.devices
   python -m dronesim.main --fleet-size 10
   ```

4. **Observe management** independently of the data plane:

   ```bash
   az iot hub monitor-events --hub-name <HUB>                 # SoH telemetry
   az iot hub invoke-device-method --hub-name <HUB> \
     --device-id DRONE-SENSOR-001 --method-name set_state \
     --method-payload '{"state":"lost"}'                      # command -> device
   ```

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
  fixtures.py     fleet geometry (Patrick SFB stations)
  audio.py        synthetic/real audio + in-memory FLAC encode/decode
  dataplane.py    Redis Streams producer (the data plane)
  management.py   IoT Hub device client + local stub (the management plane)
  device.py       one phone = management + data + command handling
  fleet.py        orchestrates N devices + burst scheduling + ground truth
  main.py         CLI entrypoint
scripts/
  provision_iothub.sh / teardown_iothub.sh   hand-managed IoT Hub for dev
  consumer_smoketest.py                       stand-in detector / contract check
```
