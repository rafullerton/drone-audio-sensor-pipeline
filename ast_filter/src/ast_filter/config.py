"""AST voice-filter configuration. Env prefix ``AST_``.

The filter consumes the pre-filter ingress stream (``audio_bursts_raw``) as a
Redis consumer group and forwards only non-voice bursts to ``audio_bursts``, the
stream the detector / archiver / resampler consume. Voice bursts are XDEL'd from
Redis (and audited, audio-free) so they are never archived or AE-scored.

The group (``ast``) may run **multiple replicas**: each gets a unique consumer
name (default = hostname) so Redis distributes new entries across them — this is
the throughput lever when the gate falls behind the fleet's arrival rate. Each
stream entry is delivered to exactly one consumer, so the per-entry XACK+XDEL is
still safe with N replicas.
"""

from __future__ import annotations

import os
import socket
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
    # Unique per replica so the consumer group distributes work across replicas.
    # Container Apps gives each replica a distinct hostname; AST_CONSUMER overrides.
    consumer: str = field(default_factory=lambda: _env("CONSUMER", f"ast-{socket.gethostname()}"))
    block_ms: int = field(default_factory=lambda: _env_int("BLOCK_MS", 5000))
    batch_count: int = field(default_factory=lambda: _env_int("BATCH_COUNT", 50))
    # Reclaim/sweep PEL maintenance (Redis-6.0 compatible; same pattern as the
    # validator). Raw bursts delivered but never acked (a replica crashed/
    # restarted mid-batch) are reclaimed once idle this long; dead group
    # consumers (stranded hostnames from restarts/scale-downs) are swept once
    # empty + idle. reclaim+sweep run on startup then every maintenance_interval_s.
    reclaim_idle_ms: int = field(default_factory=lambda: _env_int("RECLAIM_IDLE_MS", 300000))
    sweep_idle_ms: int = field(default_factory=lambda: _env_int("SWEEP_IDLE_MS", 900000))
    maintenance_interval_s: int = field(default_factory=lambda: _env_int("MAINTENANCE_INTERVAL_S", 300))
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
    # auto = load the backend, fall back to mock on failure; real = require it.
    mode: str = field(default_factory=lambda: _env("VOICE_MODE", "auto"))
    # silero (default, fast ONNX VAD) | ast (heavy transformer) | (mock via mode).
    backend: str = field(default_factory=lambda: _env("VOICE_BACKEND", "silero"))
    # Silero VAD ONNX model, baked into the image (no runtime download).
    silero_path: str = field(default_factory=lambda: _env("SILERO_PATH", "/app/models/silero_vad.onnx"))
    # Silero per-frame speech cut, and the seconds of *sustained* speech that =
    # score 1.0. The gate measures the longest continuous speech run so tonal
    # machine noise (drone props, fans) — short harmonic spikes — isn't mistaken
    # for speech. Drop threshold 0.5 ⇒ ~0.5 s sustained speech.
    silero_frame_threshold: float = field(default_factory=lambda: _env_float("VOICE_FRAME_THRESHOLD", 0.5))
    silero_speech_ref_seconds: float = field(default_factory=lambda: _env_float("VOICE_SPEECH_REF_SECONDS", 1.0))
    # AST checkpoint (only used when backend=ast): HF id or local dir.
    model_path: str = field(default_factory=lambda: _env("MODEL_PATH", "MIT/ast-finetuned-audioset-10-10-0.4593"))
    target_rate: int = field(default_factory=lambda: _env_int("TARGET_RATE", 16000))
    # Flag a burst as voice when the score >= this. 0.5 is the standard Silero
    # speech-probability cut; raise to be more permissive (drop less).
    threshold: float = field(default_factory=lambda: _env_float("VOICE_THRESHOLD", 0.5))


@dataclass
class Config:
    redis: RedisConfig = field(default_factory=RedisConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    cosmos: CosmosConfig = field(default_factory=CosmosConfig)
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
