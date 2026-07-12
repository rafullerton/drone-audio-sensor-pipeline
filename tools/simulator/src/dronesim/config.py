"""Simulator configuration.

Values come from environment variables (prefix ``SIM_``) with CLI overrides
layered on top in :mod:`dronesim.main`. Kept dependency-light on purpose — a
dataclass plus ``os.environ`` rather than a settings framework.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"SIM_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class RedisConfig:
    """Data-plane target. ``url`` wins if set; otherwise host/port/ssl are used.

    Azure Cache for Redis requires TLS on 6380 and a primary access key as the
    password. A local docker Redis is plaintext on 6379 with no password.
    """

    url: str = field(default_factory=lambda: _env("REDIS_URL", ""))
    host: str = field(default_factory=lambda: _env("REDIS_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("REDIS_PORT", 6379))
    password: str = field(default_factory=lambda: _env("REDIS_PASSWORD", ""))
    ssl: bool = field(default_factory=lambda: _env_bool("REDIS_SSL", False))
    stream_key: str = field(default_factory=lambda: _env("REDIS_STREAM", "audio_bursts"))
    # Approximate cap on stream length (~ memory bound). 10 devices * 1 burst /
    # 5 s -> 2 entries/s; 2000 ~= 16 min of fleet history before trim.
    maxlen: int = field(default_factory=lambda: _env_int("REDIS_MAXLEN", 2000))

    def connection_url(self) -> str:
        if self.url:
            return self.url
        scheme = "rediss" if self.ssl else "redis"
        auth = f":{self.password}@" if self.password else ""
        return f"{scheme}://{auth}{self.host}:{self.port}/0"


@dataclass
class ManagementConfig:
    """Management-plane (IoT Hub) settings.

    ``mode``:
      * ``iothub`` — connect each device to Azure IoT Hub. Requires a
        per-device connection string, looked up from ``conn_dir`` as
        ``<device_id>.conn`` (the format ``scripts/provision_iothub.sh`` writes).
      * ``local`` — no Azure dependency; telemetry and commands are logged
        locally. Lets the data plane be exercised before a hub exists.
    """

    mode: str = field(default_factory=lambda: _env("MGMT_MODE", "local"))
    conn_dir: str = field(default_factory=lambda: _env("MGMT_CONN_DIR", ".devices"))
    # Optional ``{device_id: connection_string}`` JSON map (a single container
    # secret) — preferred over per-device ``.conn`` files when set. Lets the
    # simulator report SoH twins to IoT Hub without mounting a volume.
    conn_json: str = field(default_factory=lambda: _env("MGMT_CONN_JSON", ""))
    # SoH is slow-changing state, so 60 s keeps the IoT Hub message bill low
    # (300 sensors @ 60 s ~= 432k msgs/day ~= 2 S1 units) without losing
    # meaningful fidelity. Audio detection, not SoH freshness, is the
    # real-time path.
    telemetry_interval_s: float = field(
        default_factory=lambda: _env_float("MGMT_TELEMETRY_INTERVAL_S", 60.0)
    )


@dataclass
class AudioConfig:
    sample_rate: int = field(default_factory=lambda: _env_int("AUDIO_SAMPLE_RATE", 16_000))
    burst_seconds: float = field(default_factory=lambda: _env_float("AUDIO_BURST_SECONDS", 5.0))
    # Directory of long sample .wav clips (e.g. the Shaw replay hours). When it
    # holds .wav files, each device picks ONE at random and streams it as
    # sequential 5-second clips, cycling (looping) — real audio replay. Takes
    # precedence over real_clip_dir / synthetic. Read on demand (5s/burst), so
    # the hour-long files are never fully loaded into memory.
    sample_clip_dir: str = field(default_factory=lambda: _env("AUDIO_SAMPLE_CLIP_DIR", "simulator/data/sim_clips"))
    # PER-DEVICE sample-clip overrides: JSON {device_id: dir}. A device listed here
    # streams from its own clip dir instead of sample_clip_dir (e.g. give BLANTONS-002
    # a dedicated clip set). env SIM_AUDIO_SAMPLE_CLIP_DIR_OVERRIDES.
    sample_clip_dir_overrides_raw: str = field(
        default_factory=lambda: _env("AUDIO_SAMPLE_CLIP_DIR_OVERRIDES", ""))
    sample_clip_dir_overrides: dict = field(default_factory=dict)
    # Directory of short real drone .wav clips — random 5s segment per burst
    # (the older positive-injection mode). Empty -> synthetic propeller buzz.
    real_clip_dir: str = field(default_factory=lambda: _env("AUDIO_REAL_CLIP_DIR", ""))
    noise_dbfs: float = field(default_factory=lambda: _env_float("AUDIO_NOISE_DBFS", -32.0))

    def __post_init__(self) -> None:
        if self.sample_clip_dir_overrides_raw:
            try:
                self.sample_clip_dir_overrides = {
                    str(k): str(v) for k, v in json.loads(self.sample_clip_dir_overrides_raw).items()}
            except (ValueError, AttributeError):
                self.sample_clip_dir_overrides = {}

    def clip_dir_for(self, device_id: str) -> str:
        """Per-device sample-clip dir: an override if set, else the fleet default."""
        return self.sample_clip_dir_overrides.get(device_id, self.sample_clip_dir)


@dataclass
class FleetConfig:
    size: int = field(default_factory=lambda: _env_int("FLEET_SIZE", 10))
    # Seconds between burst cycles across the fleet.
    cadence_s: float = field(default_factory=lambda: _env_float("FLEET_CADENCE_S", 5.0))
    # How drone events are scheduled: "round_robin" (one device per cycle, in
    # turn), "random" (each device fires with prob drone_prob), "all_noise"
    # (negative control), "all_drone" (saturation test).
    drone_mode: str = field(default_factory=lambda: _env("FLEET_DRONE_MODE", "round_robin"))
    drone_prob: float = field(default_factory=lambda: _env_float("FLEET_DRONE_PROB", 0.1))
    # Run for this many seconds then stop (0 = forever).
    duration_s: float = field(default_factory=lambda: _env_float("FLEET_DURATION_S", 0.0))
    # Spread device startup over this many seconds (0 = all at once). Avoids the
    # horizontal cold-start spike: a large fleet coming up together hits the
    # pipeline with full load in the first cycle; ramping the device starts lets
    # load climb gradually so even a not-fully-warm pipeline absorbs it.
    startup_ramp_s: float = field(default_factory=lambda: _env_float("FLEET_STARTUP_RAMP_S", 0.0))
    ground_truth_path: str = field(
        default_factory=lambda: _env("FLEET_GROUND_TRUTH", "ground_truth.jsonl")
    )
    seed: int = field(default_factory=lambda: _env_int("FLEET_SEED", 7))


@dataclass
class IngestConfig:
    """Signed-feeder mode: instead of XADD-ing to Redis, each device signs its
    burst (Barrel Proof ES256 JWS) and POSTs to the `ingest` HTTPS endpoint, just
    like a real phone — so the sim exercises the full verify/registry path.

      * ``signed``        — turn the path on (else the simulator XADDs to Redis).
      * ``url``           — ingest /v1/bursts endpoint.
      * ``token``         — bearer token (ingest allowlist owner must cover the
                            sim device ids, e.g. ``BLANTONS-*``).
      * ``signing_keys``  — JSON ``{device_id: PKCS8 PEM}`` map of per-device
                            private keys (the `sim-signing-keys` secret).
    """

    signed: bool = field(default_factory=lambda: _env_bool("SIGNED", False))
    url: str = field(default_factory=lambda: _env("INGEST_URL", ""))
    token: str = field(default_factory=lambda: _env("INGEST_TOKEN", ""))
    signing_keys: str = field(default_factory=lambda: _env("SIGNING_KEYS", ""))
    # Key rotation (test): each device requests this key TTL (server clamps to its
    # policy), and rolls its key when within ROTATE_LEAD_S of expiry. The first
    # burst forces a "reregister" rotation off the bootstrap key.
    rotate_url: str = field(default_factory=lambda: _env("ROTATE_URL", ""))
    rotate_ttl_s: int = field(default_factory=lambda: _env_int("ROTATE_TTL_S", 7200))
    rotate_lead_s: int = field(default_factory=lambda: _env_int("ROTATE_LEAD_S", 3600))


@dataclass
class Config:
    redis: RedisConfig = field(default_factory=RedisConfig)
    management: ManagementConfig = field(default_factory=ManagementConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    fleet: FleetConfig = field(default_factory=FleetConfig)
    ingest: IngestConfig = field(default_factory=IngestConfig)
    # Provenance tag stamped on every burst. The archiver routes bursts whose
    # origin is "sim" under a dedicated blob prefix so simulator data can carry
    # a cheap, self-deleting storage lifecycle, distinct from real devices.
    origin: str = field(default_factory=lambda: _env("ORIGIN", "sim"))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))

    @property
    def burst_samples(self) -> int:
        return int(self.audio.sample_rate * self.audio.burst_seconds)
