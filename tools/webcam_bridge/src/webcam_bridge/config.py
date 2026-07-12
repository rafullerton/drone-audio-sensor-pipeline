"""Webcam bridge configuration.

Mirrors the Shaw bridge, but the audio source is a public live webcam (a
YouTube live stream with an audio track) instead of the QST API. Settings use
the ``WEBCAM_`` env prefix.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _wenv(name: str, default: str) -> str:
    return os.environ.get(f"WEBCAM_{name}", default)


def _wenv_int(name: str, default: int) -> int:
    return int(_wenv(name, str(default)))


def _wenv_float(name: str, default: float) -> float:
    return float(_wenv(name, str(default)))


@dataclass
class IngestConfig:
    url: str = field(default_factory=lambda: _wenv("INGEST_URL", "http://localhost:8080/v1/bursts"))
    token: str = field(default_factory=lambda: _wenv("INGEST_TOKEN", ""))


@dataclass
class ManagementConfig:
    # local (log only, no IoT Hub) or iothub (per-device .conn from register script)
    mode: str = field(default_factory=lambda: _wenv("MGMT_MODE", "local"))
    conn_dir: str = field(default_factory=lambda: _wenv("MGMT_CONN_DIR", ".devices"))
    telemetry_interval_s: float = field(default_factory=lambda: _wenv_float("MGMT_TELEMETRY_INTERVAL_S", 60.0))


@dataclass
class FeedConfig:
    burst_seconds: float = field(default_factory=lambda: _wenv_float("BURST_SECONDS", 5.0))
    # Decode + resample every feed to this rate (Hz). 16 kHz = phone-native, so a
    # webcam burst is indistinguishable from a phone burst downstream.
    target_rate: int = field(default_factory=lambda: _wenv_int("TARGET_RATE", 16000))
    # Comma-separated feed device-ids to run (empty = whole roster).
    feeds: str = field(default_factory=lambda: _wenv("FEEDS", ""))
    # Wait this long before reconnecting after a stream ends or errors.
    reconnect_delay_s: float = field(default_factory=lambda: _wenv_float("RECONNECT_DELAY_S", 10.0))
    # yt-dlp format selector — prefer audio-only, else the smallest muxed stream
    # (many live cams are muxed-only; no point pulling 1080p just for audio).
    ytdlp_format: str = field(default_factory=lambda: _wenv("YTDLP_FORMAT", "bestaudio/worst"))
    # YouTube player client. Default "android_vr" sidesteps the PO-token segment
    # 403s that block the default web/tv clients on many networks. Empty = let
    # yt-dlp choose (harmless/ignored for non-YouTube feeds).
    ytdlp_client: str = field(default_factory=lambda: _wenv("YTDLP_CLIENT", "android_vr"))


@dataclass
class Config:
    ingest: IngestConfig = field(default_factory=IngestConfig)
    management: ManagementConfig = field(default_factory=ManagementConfig)
    feed: FeedConfig = field(default_factory=FeedConfig)
    origin: str = field(default_factory=lambda: _wenv("ORIGIN", "webcam"))
    # Synthetic ambient audio instead of hitting yt-dlp/ffmpeg (local testing).
    mock_audio: bool = field(default_factory=lambda: _wenv("MOCK_AUDIO", "false").lower() in {"1", "true", "yes"})
    log_level: str = field(default_factory=lambda: _wenv("LOG_LEVEL", "INFO"))
