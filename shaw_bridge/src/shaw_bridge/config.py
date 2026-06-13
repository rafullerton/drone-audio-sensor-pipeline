"""Shaw bridge configuration.

QST credentials use the ``QST_*`` env names (same as the GCP puller's .env);
bridge settings use the ``SHAW_`` prefix.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _senv(name: str, default: str) -> str:
    return os.environ.get(f"SHAW_{name}", default)


def _senv_int(name: str, default: int) -> int:
    return int(_senv(name, str(default)))


def _senv_float(name: str, default: float) -> float:
    return float(_senv(name, str(default)))


@dataclass
class QstConfig:
    kc_url: str = field(default_factory=lambda: _env("QST_KC_URL"))
    realm: str = field(default_factory=lambda: _env("QST_REALM"))
    client_id: str = field(default_factory=lambda: _env("QST_CLIENT_ID"))
    client_secret: str = field(default_factory=lambda: _env("QST_CLIENT_SECRET"))
    api_base: str = field(default_factory=lambda: _env("QST_API_BASE", "https://qst.project-argos.com"))
    channel: str = field(default_factory=lambda: _senv("QST_CHANNEL", "Scell"))

    def configured(self) -> bool:
        return all([self.kc_url, self.realm, self.client_id, self.client_secret, self.api_base])


@dataclass
class IngestConfig:
    url: str = field(default_factory=lambda: _senv("INGEST_URL", "http://localhost:8080/v1/bursts"))
    token: str = field(default_factory=lambda: _senv("INGEST_TOKEN", ""))


@dataclass
class ManagementConfig:
    # local (log only, no IoT Hub) or iothub (per-device .conn from register script)
    mode: str = field(default_factory=lambda: _senv("MGMT_MODE", "local"))
    conn_dir: str = field(default_factory=lambda: _senv("MGMT_CONN_DIR", ".devices"))
    telemetry_interval_s: float = field(default_factory=lambda: _senv_float("MGMT_TELEMETRY_INTERVAL_S", 60.0))


@dataclass
class PullConfig:
    burst_seconds: float = field(default_factory=lambda: _senv_float("BURST_SECONDS", 5.0))
    # Stay this far behind real time — QST stores whole clips, available with
    # some lag after capture. Kept tight (20s) to stay close to live: the bridge
    # now WAITS on a partial sub-burst sliver at QST's frontier (leaves the
    # cursor put) instead of skipping it, so a small lag can't lose data — it
    # just self-limits freshness to whatever QST actually has. Lower if QST's
    # frontier proves consistently fresher; raise if you see frontier churn.
    lag_seconds: float = field(default_factory=lambda: _senv_float("LAG_SECONDS", 20.0))
    # How much audio to request per poll (chunked into burst_seconds bursts).
    window_seconds: float = field(default_factory=lambda: _senv_float("WINDOW_SECONDS", 30.0))
    poll_interval_s: float = field(default_factory=lambda: _senv_float("POLL_INTERVAL_S", 30.0))
    # Comma-separated station ids (e.g. "SH002,SH006"); empty = all SH stations.
    stations: str = field(default_factory=lambda: _senv("STATIONS", ""))
    # Resample bursts to this rate before sending (0 = keep native, 8 kHz for SH).
    target_rate: int = field(default_factory=lambda: _senv_int("TARGET_RATE", 0))
    # Paced emission: when caught up to QST's frontier, space each burst's POST
    # ~burst_seconds apart (instead of dumping a whole poll's worth at once) so
    # the burst ARRIVES like a real phone — one every 5 s — and the live
    # spectrogram renders as a smooth stream rather than clumps with black gaps
    # between polls. Only paces small frontier-sized batches; a backlog larger
    # than pace_max_bursts is still flushed fast so catch-up is never throttled.
    pace_emission: bool = field(default_factory=lambda: _senv("PACE_EMISSION", "1") not in ("0", "false", "False"))
    pace_max_bursts: int = field(default_factory=lambda: _senv_int("PACE_MAX_BURSTS", 6))


@dataclass
class Config:
    qst: QstConfig = field(default_factory=QstConfig)
    ingest: IngestConfig = field(default_factory=IngestConfig)
    management: ManagementConfig = field(default_factory=ManagementConfig)
    pull: PullConfig = field(default_factory=PullConfig)
    origin: str = field(default_factory=lambda: _senv("ORIGIN", "argos"))
    # Use synthetic audio instead of hitting the live QST API (local testing).
    mock_audio: bool = field(default_factory=lambda: _senv("MOCK_AUDIO", "false").lower() in {"1", "true", "yes"})
    log_level: str = field(default_factory=lambda: _senv("LOG_LEVEL", "INFO"))
