# Raspberry Pi sensor kit

A ready-to-run acoustic sensor for the drone-audio pipeline, targeting a
**Raspberry Pi 3B** with a USB microphone and an optional **LoRa HAT**.

It captures 5-second 16 kHz mono FLAC bursts, streams them to the Azure US-Gov
ingest over the pipeline's device-signed HTTPS API, reports rich State-of-Health,
polls the cloud for config, and rotates its signing key — all as a systemd service.

---

## Read this first: what LoRa can and cannot do

**LoRa cannot carry the audio.** This is not a tuning problem; it is three orders
of magnitude.

| | |
|---|---|
| One burst | 5 s @ 16 kHz mono S16 = 160,000 B PCM → **~80 kB FLAC** |
| LoRa SF7/BW125 | ~5.5 kbit/s PHY → **~2–3 kbit/s usable** |
| Airtime for one burst | **~2 minutes** |
| Bursts produced | **one every 5 seconds** |

That is ~24× too slow before regulation. With regulation it is far worse: under
EU868's 1% duty cycle a node gets ~36 s of airtime per hour — about **24 kB, less
than a third of a single burst**. US915 has no duty cycle but a 400 ms dwell limit
that caps payloads near 240 bytes.

So this kit uses:

- **Wi-Fi / Ethernet / cellular → audio bursts + full SoH.** The real data plane.
- **LoRa → a ~20-byte telemetry sideband.** Compact SoH and detection beacons, for
  when the IP uplink is down or absent.

A LoRa-only node is a **presence and alert device**, not an audio sensor. If your
tester needs remote audio, they need an IP path — cellular modem, point-to-point
Wi-Fi, or a Starlink/BGAN backhaul.

The radio hop is also **unauthenticated**: an ES256 signature is 64 bytes and does
not fit in a 20-byte beacon. `lora_gateway.py` re-signs with its own key and tags
forwarded telemetry `sourceAuthenticated: false`. Treat it as advisory.

---

## Hardware

| Item | Notes |
|---|---|
| Raspberry Pi 3B | 4×A53 1.2 GHz, 1 GB RAM. Capture + FLAC uses well under one core. |
| **USB microphone** | **Required — the Pi has no audio input.** A USB sound card with an electret, or a ReSpeaker USB. |
| Power supply | **5 V 2.5 A genuine.** See the under-voltage note below. |
| microSD | A8/A1-rated card. The spool writes continuously when the uplink drops. |
| LoRa HAT *(optional)* | Any SX1276/SX1278: Dragino LoRa/GPS HAT, Adafruit RFM95 Bonnet, Waveshare SX127x. |
| GPS | Often on the LoRa HAT (the Dragino has one). Supplies position **and** an RTC-less Pi's clock. |

**I2S microphones**: possible, but most full-size LoRa HATs cover the GPIO header
and I2S wants GPIO 18–21. USB is the path of least resistance here.

**Under-voltage is the number-one Pi field failure.** A marginal supply or a thin
USB cable makes the SoC drop clock and the USB bus brown out — the mic starts
dropping frames with nothing in the application logs. The kit reports
`vcgencmd get_throttled` on every heartbeat, including the sticky "ever since
boot" bits, so a 03:00 brownout is still visible at noon. Any under-voltage is a
hardware fault, not a software bug.

---

## Install

```bash
sudo ./install.sh
sudo nano /etc/drone-sensor/sensor.toml      # ingest_url, otp, audio_device
sudo /opt/drone-sensor/venv/bin/python /var/lib/drone-sensor/current/pi_sensor.py --selftest
sudo systemctl start drone-sensor
journalctl -u drone-sensor -f
```

`--selftest` probes the microphone, captures one real window, prints the full SoH
payload, and checks the LoRa radio — all without enrolling. Run it before starting
the service.

Find your microphone with `arecord -l` and set e.g. `audio_device = "plughw:1,0"`.
Use `plughw`, not `hw`: most USB mics do 44.1/48 kHz only, and `plughw` lets ALSA
resample to the 16 kHz the pipeline requires.

For LoRa or GPS, enable the buses first: `sudo raspi-config` → Interface Options →
**SPI on**, **Serial port**: login shell **off**, hardware serial **on**.

---

## Enrollment

Identity is a **P-256 key the device holds** — no passwords, no API keys. Every
request is an ES256 signature the cloud verifies before trusting any field.

- **With an OTP** (`otp = "..."`) the sensor auto-activates and gets its device id.
- **Without one** it lands in the operator's approval queue; the daemon polls until
  approved, then starts streaming on its own.

`/var/lib/drone-sensor/device.pem` **is the sensor's identity.** Back it up before
reimaging the SD card — a new key is a new `kid`, which is a brand-new sensor
needing fresh enrollment and a fresh approval.

The sensor's **site is never sent and never returned**. The cloud assigns it.

---

## Timekeeping — why the sensor may hold bursts

A Pi 3B has **no battery-backed RTC**. On a cold boot without a network it comes
up in 1970 and would stamp every burst with a wrong `captured_ms` — which files
audio into the wrong archive hour downstream. Corrupting the archive is worse than
delaying it, so:

> The daemon **refuses to upload** until the clock is trustworthy (NTP-synced, a
> GPS fix, or at minimum a plausible year). Bursts spool to disk meanwhile and
> flush once time is good.

`ntpSynchronized`, `clockSource`, `clockPlausible` and `clockYear` are on every
heartbeat, so a quiet sensor is diagnosable. For deployments without connectivity,
a GPS HAT is the fix.

---

## Offline buffering

When the uplink drops, bursts spool to `/var/lib/drone-sensor/spool` — FIFO,
oldest-drop, bounded by `spool_max_files` (default ~160 MB ≈ 2.8 h of audio) and
`spool_max_age_s` (6 h). Live audio uploads first; the backlog drains behind it.
`spoolDepth` and `spoolDropped` are reported in SoH.

---

## State of Health

The ingest stores SoH **verbatim** — it strips only the envelope keys and keeps
everything else, so new fields reach Redis `sensors:soh` and the Cosmos
`soh_history` series with no server change. Field names reuse the phone's
vocabulary where the concept matches, so a Pi renders next to a phone in the admin.

| Group | Fields |
|---|---|
| **Power** ⚠ | `throttledFlags` `underVoltageNow/Ever` `freqCappedNow/Ever` `throttledNow/Ever` `softTempLimitNow/Ever` `powerHealthy` `coreVoltageV` |
| Identity | `deviceType` `piModel` `piRevision` `piSerial` `hostname` `appVersion` |
| CPU | `cpuTempC` `cpuFreqMhz` `cpuFreqMaxMhz` `cpuUsagePercent` `loadAvg1/5/15` `thermalState` |
| Memory | `ramTotalBytes` `ramAvailBytes` `ramLowMemory` |
| Disk | `freeDiskBytes` `diskTotalBytes` `rootfsReadOnly` `spoolBacklogFiles` |
| Uptime | `bootUptimeMs` `processUptimeMs` `osRelease` `kernel` |
| Network | `networkType` `networkInterface` `wifiRssiDbm` `wifiSsid` `linkSpeedMbps` |
| **Clock** | `ntpSynchronized` `clockSource` `clockPlausible` `clockYear` |
| Capture | `captureActive` `microphoneActive` `audioInput` `framesSent` `droppedFrames` `captureRestarts` `lastSeq` `sampleRate` |
| Stream | `burstsUploaded` `uploadFailures` `txBytesCumulative` `reconnectCount` `spoolDepth` `spoolDropped` `lastError` |
| GPS | `latitude` `longitude` `altitude` `gpsFixQuality` `gpsSatellites` `gpsHdop` `gpsAccuracyM` `gpsFixAgeMs` `locationStatus` |
| LoRa | `loraPresent` `loraFrequencyHz` `loraSpreadingFactor` `loraTxCount` `loraRxCount` `loraRssiDbm` `loraSnrDb` `loraLastTxMs` |

Bare `latitude`/`longitude` are enough — the ingest builds the structured
`location` object the admin's fix-time indicator reads. **Never report 0/0**: the
pipeline treats Null Island as "no fix" and such a station becomes archive-only
with no detection. The GPS reader already suppresses it.

Add a probe to `pi_soh.collect()` and it flows through end to end with no server
change.

---

## LoRa sideband

On the sensor, set `lora_enabled = true` and a unique `lora_node_id`. Each
heartbeat also transmits a ~20-byte beacon.

On a Pi that **does** have connectivity:

```bash
sudo /opt/drone-sensor/venv/bin/python /var/lib/drone-sensor/current/lora_gateway.py --print-only
```

`--print-only` decodes beacons to stdout without forwarding — the right way to
prove the radio link before involving the cloud. Drop the flag to enroll the
gateway and forward telemetry into the pipeline.

Map each node to its own device id in `/etc/drone-sensor/gateway.toml`:

```toml
ingest_url = "https://drone-audio-ingest.<...>.us"
lora_frequency_hz = 903900000
lora_spreading_factor = 9

[nodes]
1 = "PI-NORTH-01"
2 = "PI-SOUTH-01"
```

Check your airtime budget before choosing a spreading factor:

```bash
python3 lora_link.py     # prints beacon sizes and beacons/hour per SF
```

Set `lora_frequency_hz` to your licensed band — **903.9 MHz US915** or
**868.1 MHz EU868**. Transmitting outside it is a regulatory violation.

---

## OTA — pushing updates

The sensor honours the OTA descriptor in the Azure-signed device-config, the same
channel the phone fleet uses:

```json
"ota": { "version_code": 3, "url": "https://…/pi-kit-3.tar.gz", "sha256": "<hex>" }
```

To ship a change:

```bash
# 1. bump VERSION_CODE in pi_sensor.py  (the fleet ignores anything <= current)
# 2. build
./make_ota_bundle.sh
# 3. upload dist/pi-kit-<N>.tar.gz somewhere the sensor can reach over HTTPS
# 4. paste the printed "ota" object into the device's config document
```

It lands on the next config poll (`config_interval_s`, default 300 s).

**Layout.** Code lives in `/var/lib/drone-sensor/releases/<version_code>/` with a
`current` symlink; the venv stays in `/opt/drone-sensor` and is never updated OTA.
Activation is an atomic symlink rename, so the daemon never sees a half-written
tree. The service runs `ProtectSystem=strict`, which is why code is under
`/var/lib` — it is the only path the service may write.

**Safety.** A new release is provisional until it delivers one SoH heartbeat.
Three restarts without confirming — crash loop, syntax error, missing dep — and
the next start rolls back to the previous release and **pins** the sensor so the
same bad version is not immediately re-fetched. Clear a pin by reinstalling by
hand, or by deleting `/var/lib/drone-sensor/ota-pinned.json`.

Watch a rollout in SoH: `appVersionCode`, `otaPhase` (`idle` / `provisional` /
`pinned`), `otaPendingVersion`, `otaAttempts`, `otaRejectedVersion`.

> **OTA requires `azure_public_key_pem`.** The descriptor names code this daemon
> runs as root; the Azure signature over the config is the only thing that makes
> honouring it safe. Without a pinned key the sensor logs the offer and refuses.
> The `sha256` proves integrity of the payload, not authenticity of the offer —
> both are needed.

A remote `command` (`{"id", "action"}`) rides the same config: `restart` and
`reboot` are supported. `wipe` is deliberately not — on this sensor the only
thing to wipe is the identity key, which would strand the device pending a fresh
human approval.

## Files

| File | Purpose |
|---|---|
| `pi_sensor.py` | The daemon: enroll → capture → stream, SoH, config, rotation, spool. |
| `pi_audio.py` | Continuous ALSA capture → 5 s windows → FLAC, with drift-free timestamps. |
| `pi_soh.py` | Pi State-of-Health collector. Add new probes here. |
| `pi_ota.py` | OTA: download, verify, atomic swap, confirm-or-rollback. |
| `make_ota_bundle.sh` | Builds a release tarball and prints the descriptor to publish. |
| `pi_gps.py` | NMEA reader for a HAT's GNSS — position and an RTC-less Pi's clock. |
| `lora_link.py` | SX127x driver + compact beacon codec + airtime calculator. |
| `lora_gateway.py` | Receives beacons on a connected Pi and forwards them. |
| `barrel_proof.py` | ES256 JWS signing spine (from the parent SDK). |
| `sensor_client.py` | The pipeline HTTP client (from the parent SDK). |
| `install.sh` | apt deps, venv, config, systemd unit. |
| `sensor.toml.example` | Annotated configuration. |

---

## Troubleshooting

| Symptom | Cause |
|---|---|
| `arecord not found` | `sudo apt install alsa-utils` |
| Capture opens but audio is silence | Wrong card. `arecord -l`, then set `plughw:N,0`. Check `alsamixer` capture level. |
| `droppedFrames` climbing, `captureRestarts` rising | Almost always under-voltage. Check `throttledFlags`; replace the PSU/cable before debugging software. |
| Sensor enrolled but sends nothing | `capture_enabled=false` from cloud config, or the clock gate — check `ntpSynchronized` and `clockPlausible`. |
| `no SX127x on SPI (REG_VERSION=0x00)` | SPI not enabled (`raspi-config`), HAT unseated, or a non-default CS pin. |
| GPS never fixes | Needs sky view and up to ~15 min cold start. Confirm NMEA first: `cat /dev/serial0`. Disable the serial login shell. |
| 401 after ~2 hours | Key expired; rotation failed. The daemon re-rotates then re-enrolls automatically — check for network errors around the timestamp. |
| Enrollment stuck `pending` | Expected without an OTP. A human must approve it on the operator's page. |
