#!/usr/bin/env python3
"""drone-sensor — Raspberry Pi acoustic sensor daemon.

Captures 5 s / 16 kHz mono FLAC bursts and streams them to the pipeline's signed
HTTPS ingest, alongside SoH heartbeats, config polling and key rotation. An
optional LoRa HAT carries a compact telemetry sideband when IP is unavailable.

    python3 pi_sensor.py --config /etc/drone-sensor/sensor.toml

Design notes worth knowing before you change anything:

* TIME IS GATED. A Pi 3B has no RTC. Streaming with a wrong clock writes bursts
  into the wrong archive hour, which is worse than not streaming — it corrupts
  data rather than delaying it. The daemon refuses to send until the clock is
  plausible (NTP-synced, GPS-fixed, or at minimum a sane year) and says so in
  every heartbeat so the silence is diagnosable.

* BURSTS SPOOL TO DISK when the uplink is down, bounded by size and age. A field
  sensor that drops audio during a 10-minute Wi-Fi outage is a sensor that loses
  the event you deployed it for. The spool is FIFO with oldest-drop.

* KEYS ROTATE ON A TIMER. Server-side keys expire (~2 h). Rotation is attempted
  at half the TTL, and a 401 triggers an immediate re-rotate then re-enroll.

* CAPTURE RUNS IN A THREAD, upload in the main loop, joined by a bounded queue.
  Encoding must not block on the network, and the network must not stall capture.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pi_audio
import pi_ota
import pi_soh
from sensor_client import DEFAULT_INGEST_URL, PipelineError, SensorClient  # noqa: E402

try:
    import tomllib
except ModuleNotFoundError:            # Python < 3.11 (Raspberry Pi OS Bullseye)
    import tomli as tomllib            # type: ignore

LOG = logging.getLogger("drone-sensor")
# VERSION_CODE is what the cloud's OTA descriptor is compared against — bump it
# on every release you intend to push, or the fleet will ignore the update.
# APP_VERSION is the human label shown in the admin.
# 1.2.0: IMU status in SoH (read from kernel IIO when an IMU is attached; reports
#        imuStatus="no-accel" when there is none) + `monitor_type` on enrollment.
VERSION_CODE = 3
APP_VERSION = "pi-kit-1.2.0"
# WHICH software family this is, in the same vocabulary Bonded ("bonded") and
# Gauger ("gauger") send, so the approval queue names every sensor the same way.
MONITOR_TYPE = "pi-kit"

DEFAULTS = {
    "ingest_url": DEFAULT_INGEST_URL,
    "key_path": "/var/lib/drone-sensor/device.pem",
    "state_path": "/var/lib/drone-sensor/state.json",
    "spool_dir": "/var/lib/drone-sensor/spool",
    "azure_public_key_pem": "",
    "otp": "",
    "audio_device": "auto",
    "flac_level": 5,
    "soh_interval_s": 60,
    "config_interval_s": 300,
    "rotate_interval_s": 2700,          # 45 min, half of a 2 h server TTL
    "spool_max_files": 2000,            # ~160 MB of FLAC — hours of audio
    "spool_max_age_s": 21600,           # 6 h; older audio is rarely actionable
    "gps_enabled": True,
    "gps_port": "",
    "lora_enabled": False,
    "lora_frequency_hz": 903_900_000,
    "lora_spreading_factor": 9,
    "lora_node_id": 1,
    "lora_beacon_interval_s": 300,
    "ota_enabled": True,
    "model": "raspberrypi-3b",
}


def load_config(path: str | None) -> dict:
    cfg = dict(DEFAULTS)
    if path and os.path.isfile(path):
        with open(path, "rb") as fh:
            cfg.update(tomllib.load(fh))
    for key in cfg:                     # env override: SENSOR_<UPPER>
        env = os.environ.get("SENSOR_" + key.upper())
        if env is not None:
            cur = cfg[key]
            cfg[key] = (env.lower() in ("1", "true", "yes") if isinstance(cur, bool)
                        else type(cur)(env) if isinstance(cur, (int, float)) else env)
    return cfg


class Spool:
    """Bounded on-disk FIFO of bursts awaiting upload."""

    def __init__(self, directory: str, max_files: int, max_age_s: int) -> None:
        self.dir = directory
        self.max_files = max_files
        self.max_age_s = max_age_s
        os.makedirs(directory, exist_ok=True)

    def _paths(self) -> list[str]:
        try:
            names = sorted(n for n in os.listdir(self.dir) if n.endswith(".burst"))
        except FileNotFoundError:
            return []
        return [os.path.join(self.dir, n) for n in names]

    def put(self, audio: bytes, meta: dict) -> None:
        name = f"{meta['captured_ms']:013d}-{meta['sequence']:08d}.burst"
        tmp = os.path.join(self.dir, name + ".tmp")
        with open(tmp, "wb") as fh:
            header = json.dumps(meta).encode()
            fh.write(len(header).to_bytes(4, "big") + header + audio)
        os.replace(tmp, os.path.join(self.dir, name))
        self.prune()

    def take(self) -> tuple[bytes, dict, str] | None:
        for path in self._paths():
            try:
                with open(path, "rb") as fh:
                    n = int.from_bytes(fh.read(4), "big")
                    meta = json.loads(fh.read(n))
                    return fh.read(), meta, path
            except Exception:
                self._unlink(path)
        return None

    def _unlink(self, path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    def done(self, path: str) -> None:
        self._unlink(path)

    def prune(self) -> int:
        paths = self._paths()
        dropped = 0
        cutoff = time.time() - self.max_age_s
        for path in paths:
            try:
                if os.path.getmtime(path) < cutoff:
                    self._unlink(path); dropped += 1
            except OSError:
                pass
        paths = self._paths()
        # Oldest-drop: with a full spool, fresh audio is worth more than stale.
        for path in paths[: max(0, len(paths) - self.max_files)]:
            self._unlink(path); dropped += 1
        return dropped

    def depth(self) -> int:
        return len(self._paths())


class Sensor:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.stop = threading.Event()
        self.boot_id = f"pi-{uuid.uuid4().hex[:12]}"
        self.spool = Spool(cfg["spool_dir"], cfg["spool_max_files"], cfg["spool_max_age_s"])
        self.q: queue.Queue = queue.Queue(maxsize=8)
        self.capture = pi_audio.AudioCapture(cfg["audio_device"], flac_level=cfg["flac_level"])
        self.gps = None
        self.lora = None
        self.client: SensorClient | None = None
        self.capture_enabled = True
        self.uploaded = 0
        self.upload_failures = 0
        self.tx_bytes = 0
        self.reconnects = 0
        self.spool_dropped = 0
        self.last_error = ""
        self.ota = pi_ota.OtaManager(os.path.dirname(cfg["state_path"]), VERSION_CODE)
        # True once the pinned Azure key is in use — OTA refuses to install
        # without it, since an unverified descriptor is an RCE path.
        self.responses_verified = False
        self._ota_confirmed = False
        self._seen_commands: set[str] = set()

    # -- setup -------------------------------------------------------------

    def build_client(self) -> SensorClient:
        azure_pub = None
        pem = self.cfg.get("azure_public_key_pem") or ""
        if pem and os.path.isfile(pem):
            from cryptography.hazmat.primitives import serialization
            with open(pem, "rb") as fh:
                azure_pub = serialization.load_pem_public_key(fh.read())
        elif not pem:
            LOG.warning("azure_public_key_pem not set — cloud responses will NOT be "
                        "verified, and OTA will be REFUSED. Acceptable for a first "
                        "bring-up only.")
        self.responses_verified = azure_pub is not None
        os.makedirs(os.path.dirname(self.cfg["key_path"]), exist_ok=True)
        return SensorClient(self.cfg["ingest_url"], key_path=self.cfg["key_path"],
                            azure_public_key=azure_pub, device_id=self._saved_device_id())

    def _saved_device_id(self) -> str | None:
        try:
            with open(self.cfg["state_path"]) as fh:
                return json.load(fh).get("device_id") or None
        except Exception:
            return None

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.cfg["state_path"]), exist_ok=True)
            with open(self.cfg["state_path"], "w") as fh:
                json.dump({"device_id": self.client.device_id if self.client else None,
                           "boot_id": self.boot_id}, fh)
        except Exception:
            pass

    def start_optional_hardware(self) -> None:
        if self.cfg["gps_enabled"]:
            try:
                import pi_gps
                reader = pi_gps.GpsReader(self.cfg["gps_port"] or None)
                self.gps = reader if reader.start() else None
                LOG.info("GPS: %s", f"reading {reader.port}" if self.gps else "no device found")
            except Exception as exc:
                LOG.warning("GPS unavailable: %s", exc)
        if self.cfg["lora_enabled"]:
            try:
                import lora_link
                radio = lora_link.Sx127x(
                    frequency_hz=self.cfg["lora_frequency_hz"],
                    spreading_factor=self.cfg["lora_spreading_factor"])
                radio.open()
                self.lora = radio
                LOG.info("LoRa: SX127x up at %.3f MHz SF%d (telemetry sideband only — "
                         "audio goes over IP)", radio.frequency_hz / 1e6, radio.sf)
            except Exception as exc:
                LOG.warning("LoRa unavailable: %s", exc)

    # -- enrollment --------------------------------------------------------

    def ensure_enrolled(self) -> bool:
        assert self.client is not None
        if self.client.device_id:
            return True
        try:
            status, device_id = self.client.enroll(
                otp=self.cfg["otp"] or None, model=self.cfg["model"],
                app_version=APP_VERSION, monitor_type=MONITOR_TYPE)
        except PipelineError as exc:
            LOG.error("enrollment failed: %s", exc)
            self.last_error = str(exc)[:200]
            return False
        LOG.info("enroll -> status=%s device_id=%s", status, device_id or "(unassigned)")
        if status == "pending":
            LOG.info("queued for operator approval; polling until active")
            try:
                device_id = self.client.wait_until_active(interval_s=20, timeout_s=86400)
            except PipelineError as exc:
                LOG.error("approval wait ended: %s", exc)
                return False
        elif status == "rejected":
            LOG.error("enrollment REJECTED (OTP incident) — need a fresh OTP")
            return False
        LOG.info("active as device_id=%s", device_id)
        self._save_state()
        return bool(device_id)

    # -- threads -----------------------------------------------------------

    def capture_thread(self) -> None:
        devices = pi_audio.detect_capture_devices()
        if not devices:
            LOG.error("NO ALSA CAPTURE DEVICE FOUND. `arecord -l` lists no "
                      "soundcards — a Pi has no built-in capture, so a USB "
                      "microphone must be attached. Capture will keep retrying.")
        else:
            LOG.info("capture devices: %s (using %s)", ", ".join(devices),
                     pi_audio.resolve_device(self.cfg["audio_device"]))
        for flac, captured_ms, seq in self.capture.windows():
            if self.stop.is_set():
                break
            if not self.capture_enabled:
                continue
            meta = {"captured_ms": captured_ms, "sequence": seq,
                    "boot_id": self.boot_id,
                    "message_id": f"{self.boot_id}-{seq}"}
            fix = self.gps.snapshot() if self.gps else {}
            for k, src in (("latitude", "latitude"), ("longitude", "longitude"),
                           ("altitude", "altitude")):
                if isinstance(fix.get(src), (int, float)):
                    meta[k] = fix[src]
            try:
                self.q.put_nowait((flac, meta))
            except queue.Full:
                # Uplink is behind: park it on disk rather than blocking capture.
                self.spool.put(flac, meta)

    def soh_thread(self) -> None:
        while not self.stop.is_set():
            interval = max(15, int(self.cfg["soh_interval_s"]))
            try:
                self.send_soh()
            except Exception as exc:
                LOG.debug("soh failed: %s", exc)
            self.stop.wait(interval)

    def send_soh(self) -> None:
        if self.client is None or not self.client.device_id:
            return
        payload = pi_soh.collect(
            app_version=APP_VERSION,
            capture={**self.capture.soh(),
                     "captureEnabled": self.capture_enabled,
                     "burstsUploaded": self.uploaded,
                     "uploadFailures": self.upload_failures,
                     "txBytesCumulative": self.tx_bytes,
                     "reconnectCount": self.reconnects,
                     "spoolDepth": self.spool.depth(),
                     "spoolDropped": self.spool_dropped,
                     "lastError": self.last_error},
            gps=self.gps.snapshot() if self.gps else {"locationStatus": "absent"},
            lora=self.lora.soh() if self.lora else {"loraPresent": False},
            extra=self.ota.soh(),
            spool_dir=os.path.dirname(self.cfg["spool_dir"]),
        )
        self.client.send_soh(payload)
        # The heartbeat landing is the proof a provisional OTA release works.
        if not self._ota_confirmed:
            self._ota_confirmed = True
            self.ota.confirm()
        if self.lora:
            self.beacon_lora(payload)

    def beacon_lora(self, soh: dict) -> None:
        """Mirror a 20-byte digest of the heartbeat over the radio. Cheap enough
        to send every heartbeat, and it is the only signal that survives an IP
        outage — see the airtime discussion in lora_link.py."""
        try:
            import lora_link
            frame = lora_link.pack_soh(
                node_id=int(self.cfg["lora_node_id"]),
                uptime_s=int(soh.get("bootUptimeMs", 0) // 1000),
                lat=float(soh.get("latitude") or 0.0),
                lon=float(soh.get("longitude") or 0.0),
                cpu_temp_c=float(soh.get("cpuTempC") or 0.0),
                batt_pct=int(soh.get("batteryPercent") or 100),
                flags=int(str(soh.get("throttledFlags", "0x0")), 16) & 0xFF)
            self.lora.send(frame)
        except Exception as exc:
            LOG.debug("lora beacon failed: %s", exc)

    def maintenance_thread(self) -> None:
        next_cfg = 0.0
        next_rot = time.time() + float(self.cfg["rotate_interval_s"])
        while not self.stop.is_set():
            now = time.time()
            if now >= next_cfg and self.client and self.client.device_id:
                try:
                    cfg = self.client.get_config()
                    was = self.capture_enabled
                    self.capture_enabled = bool(cfg.get("capture_enabled", True))
                    if was != self.capture_enabled:
                        LOG.info("capture_enabled -> %s (cloud config)", self.capture_enabled)
                    if cfg.get("soh_interval_s"):
                        self.cfg["soh_interval_s"] = int(cfg["soh_interval_s"])
                    self.handle_command(cfg.get("command"))
                    # Last: maybe_update() does not return if it activates —
                    # it exits so systemd restarts into the new release.
                    if self.cfg["ota_enabled"]:
                        self.ota.maybe_update(cfg.get("ota"),
                                              verified=self.responses_verified)
                except Exception as exc:
                    LOG.debug("config poll failed: %s", exc)
                next_cfg = now + float(self.cfg["config_interval_s"])
            if now >= next_rot and self.client and self.client.device_id:
                try:
                    self.client.rotate_key()
                    LOG.info("rotated signing key -> kid=%s", self.client.kid)
                except Exception as exc:
                    LOG.warning("key rotation failed (will retry): %s", exc)
                next_rot = now + float(self.cfg["rotate_interval_s"])
            self.stop.wait(5)

    def handle_command(self, command: dict | None) -> None:
        """Remote command riding the same signed config: {"id", "action"}.

        Deduped by id, since the descriptor persists in the config until an
        operator clears it and would otherwise re-fire on every poll.

        `wipe` is deliberately NOT implemented. On a phone it means factory
        reset; on this sensor the only thing to wipe is device.pem, which
        destroys the identity and forces a re-enrollment plus a fresh human
        approval — a remote action that strands the sensor. If you want that
        behaviour, make it explicit rather than inheriting the phone's verb.
        """
        if not isinstance(command, dict):
            return
        cid, action = str(command.get("id") or ""), str(command.get("action") or "")
        if not cid or not action or cid in self._seen_commands:
            return
        if not self.responses_verified:
            LOG.error("remote command %r ignored — Azure key not pinned", action)
            return
        self._seen_commands.add(cid)
        LOG.info("remote command %s: %s", cid, action)
        if action in ("restart", "reboot_app"):
            os._exit(0)                       # systemd Restart=always brings us back
        elif action == "reboot":
            subprocess.run(["systemctl", "reboot"], check=False)
        else:
            LOG.warning("unsupported command %r — ignoring", action)

    # -- upload ------------------------------------------------------------

    def _clock_ok(self) -> bool:
        clock = pi_soh.clock_health()
        if clock.get("ntpSynchronized") or (self.gps and self.gps.has_fix()):
            return True
        return bool(clock.get("clockPlausible"))

    def upload_one(self, audio: bytes, meta: dict) -> bool:
        assert self.client is not None
        try:
            self.client.send_burst(
                audio, sequence=meta["sequence"], captured_ms=meta["captured_ms"],
                boot_id=meta["boot_id"], message_id=meta["message_id"],
                latitude=meta.get("latitude"), longitude=meta.get("longitude"),
                altitude=meta.get("altitude"))
            self.uploaded += 1
            self.tx_bytes += len(audio)
            self.last_error = ""
            return True
        except PipelineError as exc:
            text = str(exc)
            self.upload_failures += 1
            self.last_error = text[:200]
            if "HTTP 401" in text or "HTTP 403" in text:
                # Key expired or was revoked: rotate, and re-enroll if that fails.
                LOG.warning("auth rejected — rotating key")
                try:
                    self.client.rotate_key()
                except Exception:
                    LOG.warning("rotation failed; re-enrolling")
                    self.client = self.build_client()
                    self.client.device_id = None
                    self.ensure_enrolled()
                self.reconnects += 1
            return False

    def run(self) -> int:
        self.ota.on_start()
        LOG.info("%s (version_code=%d)", APP_VERSION, VERSION_CODE)
        self.client = self.build_client()
        LOG.info("kid (stable identity): %s", self.client.kid)
        if not self.ensure_enrolled():
            return 1
        self.start_optional_hardware()

        threading.Thread(target=self.capture_thread, name="capture", daemon=True).start()
        threading.Thread(target=self.soh_thread, name="soh", daemon=True).start()
        threading.Thread(target=self.maintenance_thread, name="maint", daemon=True).start()

        warned_clock = False
        while not self.stop.is_set():
            if not self._clock_ok():
                if not warned_clock:
                    LOG.error("clock not trustworthy (no NTP, no GPS fix, implausible "
                              "year) — HOLDING bursts. Wrong captured_ms corrupts the "
                              "archive; spooling until time is good.")
                    warned_clock = True
                try:
                    audio, meta = self.q.get(timeout=2)
                    self.spool.put(audio, meta)
                except queue.Empty:
                    pass
                continue
            if warned_clock:
                LOG.info("clock recovered — resuming uploads")
                warned_clock = False

            # Live audio first (it is the freshest), then work off the spool.
            try:
                audio, meta = self.q.get(timeout=1)
                if not self.upload_one(audio, meta):
                    self.spool.put(audio, meta)
            except queue.Empty:
                pass
            item = self.spool.take()
            if item is not None:
                audio, meta, path = item
                if self.upload_one(audio, meta):
                    self.spool.done(path)
                else:
                    time.sleep(2)       # back off; leave it spooled
        return 0

    def shutdown(self, *_args) -> None:
        LOG.info("shutting down")
        self.stop.set()
        self.capture.stop()
        if self.gps:
            self.gps.stop()
        if self.lora:
            self.lora.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Raspberry Pi drone-audio sensor")
    ap.add_argument("--config", default="/etc/drone-sensor/sensor.toml")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--selftest", action="store_true",
                    help="probe mic/GPS/LoRa/SoH and exit without enrolling")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    cfg = load_config(args.config)

    if args.selftest:
        return selftest(cfg)

    sensor = Sensor(cfg)
    signal.signal(signal.SIGTERM, sensor.shutdown)
    signal.signal(signal.SIGINT, sensor.shutdown)
    try:
        return sensor.run()
    finally:
        sensor.shutdown()


def selftest(cfg: dict) -> int:
    print("=== capture devices ===")
    print(pi_audio.list_devices())
    print("=== SoH ===")
    print(json.dumps(pi_soh.collect(app_version=APP_VERSION), indent=2, sort_keys=True))
    print("=== one 5 s capture ===")
    cap = pi_audio.AudioCapture(cfg["audio_device"], flac_level=cfg["flac_level"])
    try:
        flac, ms, seq = next(iter(cap.windows()))
        print(f"  OK  {len(flac):,} B FLAC  captured_ms={ms}")
    except Exception as exc:
        print(f"  FAIL  {exc}")
        return 1
    finally:
        cap.stop()
    if cfg["lora_enabled"]:
        print("=== LoRa ===")
        try:
            import lora_link
            radio = lora_link.Sx127x(frequency_hz=cfg["lora_frequency_hz"],
                                     spreading_factor=cfg["lora_spreading_factor"])
            radio.open()
            print(f"  OK  SX127x at {radio.frequency_hz/1e6:.3f} MHz SF{radio.sf}")
            radio.close()
        except Exception as exc:
            print(f"  FAIL  {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
