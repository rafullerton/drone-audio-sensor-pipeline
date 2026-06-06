"""AST voice-filter configuration. Env prefix ``AST_``.

The filter is the sole consumer of the pre-filter ingress stream
(``audio_bursts_raw``) and forwards only non-voice bursts to ``audio_bursts``,
the stream the detector / archiver / resampler consume. Voice bursts are XDEL'd
from Redis (and audited, audio-free) so they are never archived or AE-scored.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"AST_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


@dataclass
class RedisConfig:
    url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    # Ingress (pre-filter) stream the producers now write to.
    source_stream: str = field(default_factory=lambda: _env("SOURCE_STREAM", "audio_bursts_raw"))
    # Clean bursts are forwarded here — the stream every downstream consumer reads.
    sink_stream: str = field(default_factory=lambda: _env("SINK_STREAM", "audio_bursts"))
    sink_maxlen: int = field(default_factory=lambda: _env_int("SINK_MAXLEN", 2000))
    # Audio-free audit of dropped (voice) bursts, for observability. Short cap.
    audit_stream: str = field(default_factory=lambda: _env("AUDIT_STREAM", "voice_suppressed"))
    audit_maxlen: int = field(default_factory=lambda: _env_int("AUDIT_MAXLEN", 1000))
    group: str = field(default_factory=lambda: _env("GROUP", "ast"))
    consumer: str = field(default_factory=lambda: _env("CONSUMER", "ast-1"))
    block_ms: int = field(default_factory=lambda: _env_int("BLOCK_MS", 5000))
    batch_count: int = field(default_factory=lambda: _env_int("BATCH_COUNT", 10))
    # Per-device audio-delivery heartbeat hashes. The AST gate sees EVERY burst
    # (clean or voice), so this is the truest "is the sensor delivering audio"
    # signal — independent of detections or voice-wiping. The admin Sensors page
    # reads these.
    heartbeat_hash: str = field(default_factory=lambda: _env("HEARTBEAT_HASH", "sensors:audio"))
    heartbeat_count_hash: str = field(default_factory=lambda: _env("HEARTBEAT_COUNT_HASH", "sensors:audio_count"))


@dataclass
class CosmosConfig:
    """Where voice-removal events are recorded as kind=voice detections (visible
    in the dashboard, NEVER put on the TAK `detections` stream). Passwordless via
    the shared managed identity (AZURE_CLIENT_ID)."""

    enabled: bool = field(default_factory=lambda: _env("COSMOS_ENABLED", "true").lower() in {"1", "true", "yes"})
    endpoint: str = field(default_factory=lambda: _env("COSMOS_ENDPOINT", ""))
    database: str = field(default_factory=lambda: _env("COSMOS_DATABASE", "drone"))
    container: str = field(default_factory=lambda: _env("COSMOS_CONTAINER", "detections"))
    sim_ttl_seconds: int = field(default_factory=lambda: _env_int("COSMOS_SIM_TTL_SECONDS", 3600))
    prod_ttl_seconds: int = field(default_factory=lambda: _env_int("COSMOS_PROD_TTL_SECONDS", 2592000))

    def ttl_for(self, origin: str) -> int:
        return self.sim_ttl_seconds if origin == "sim" else self.prod_ttl_seconds


@dataclass
class VoiceConfig:
    # auto = real AST model if torch + transformers are present, else mock.
    mode: str = field(default_factory=lambda: _env("VOICE_MODE", "auto"))
    # HF model id (baked into the image; loaded from the offline cache) or a
    # local dir. The canonical Audio Spectrogram Transformer AudioSet checkpoint.
    model_path: str = field(default_factory=lambda: _env("MODEL_PATH", "MIT/ast-finetuned-audioset-10-10-0.4593"))
    target_rate: int = field(default_factory=lambda: _env_int("TARGET_RATE", 16000))
    # Flag a burst as voice when the voice score >= this. Conservative default so
    # the gate doesn't strip drone/ambient bursts; tune with the real model.
    threshold: float = field(default_factory=lambda: _env_float("VOICE_THRESHOLD", 0.85))


@dataclass
class Config:
    redis: RedisConfig = field(default_factory=RedisConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    cosmos: CosmosConfig = field(default_factory=CosmosConfig)
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
