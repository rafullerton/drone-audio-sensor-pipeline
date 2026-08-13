"""Detector (Angels Envy) configuration (env prefix ``DETECTOR_``).

The detector is the *fast* stage: it scores every burst with the clean Angels
Envy head and applies the smoothing/suppression gate. When the gate fires it
publishes a **candidate** (audio + AE evidence) to the candidates stream — it
does NOT run the validator. Kilo validation is a separate, CPU-heavy service
(``validator/``) so the slow second opinion never stalls ingestion.
"""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"DETECTOR_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


@dataclass
class RedisConfig:
    url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    # AE prefers 16 kHz; falls back to 8 kHz when the 16k stream isn't present.
    # The detector picks `source_stream` if it exists at startup, else
    # `fallback_stream`; the AE adapter resamples up to 16 kHz regardless.
    source_stream: str = field(default_factory=lambda: _env("SOURCE_STREAM", "audio_bursts"))
    fallback_stream: str = field(default_factory=lambda: _env("FALLBACK_STREAM", "audio_bursts_8k"))
    group: str = field(default_factory=lambda: _env("GROUP", "detector"))
    # Unique per replica (= hostname) so the consumer group distributes work
    # across replicas — exactly like ast-filter. A fixed name made every replica
    # claim ONE consumer identity, so scaling out did nothing (one effective
    # worker) and audio_bursts backed up to its cap (~20s) under high load.
    consumer: str = field(default_factory=lambda: _env("CONSUMER", f"detector-{socket.gethostname()}"))
    # Comma-separated device ids this consumer group will process; everything
    # else on the stream is acked untouched. EMPTY = process everything (the
    # default, so existing deployments are unaffected).
    #
    # This exists so a SECOND consumer group can run the quad cascade (Angels
    # Envy -> detection_candidates -> Phantom) over a SUBSET of a stream another
    # detector already owns. Jordan is the case: its 26 stations sit on
    # audio_bursts_owa for Navi (OWA/Shahed targets) and we also want quad
    # detection there. A second group reads the SAME bursts — no dual-publish,
    # so no extra ring pressure and, critically, no second archiver committing
    # the same device-hour paths.
    device_allow: frozenset[str] = field(
        default_factory=lambda: frozenset(
            d.strip() for d in _env("DEVICE_ALLOW", "").split(",") if d.strip()))
    block_ms: int = field(default_factory=lambda: _env_int("BLOCK_MS", 5000))
    # 50 (was 100): each burst carries a ~100 KB audio payload, so count=100 lets
    # one replica grab ~10 MB and defer its ack while the YAMNet inference grinds
    # through it — hurting distribution across replicas. 50 is a saner middle for
    # the batched inference.
    batch_count: int = field(default_factory=lambda: _env_int("BATCH_COUNT", 50))
    # AE candidates (audio + evidence) go here for the Kilo validator to pick
    # up. Low volume — only bursts that pass the AE gate land here.
    candidates_stream: str = field(default_factory=lambda: _env("CANDIDATES_STREAM", "detection_candidates"))
    # 2000 (was 5000): candidates are TRANSIENT — the validator consumes them in
    # seconds, so a shallow ring is plenty. 5000 × ~40KB = ~200MB EACH was the bulk
    # of the Redis memory that drove the 2026-07-11 eviction; 2000 keeps ~80MB.
    candidates_maxlen: int = field(default_factory=lambda: _env_int("CANDIDATES_MAXLEN", 2000))
    # Output stage. "candidates" (default) = quad cascade: publish candidates
    # for the GANON validator. "detections" = OWA/Thrifty pipeline: publish a
    # confirmed detections-schema record DIRECT to `detections` (no validator).
    publish_mode: str = field(default_factory=lambda: _env("PUBLISH", "candidates"))
    detections_stream: str = field(default_factory=lambda: _env("DETECTIONS_STREAM", "detections"))
    detections_maxlen: int = field(default_factory=lambda: _env_int("DETECTIONS_MAXLEN", 10000))
    # Reclaim/sweep PEL maintenance (Redis-6.0 compatible; same pattern as the
    # validator). Bursts delivered but never acked (a replica crashed/restarted
    # mid-batch) are reclaimed once idle this long so they don't sit in the PEL
    # forever; dead group consumers (stranded hostnames) are swept once empty +
    # idle. reclaim+sweep run on startup then every maintenance_interval_s.
    reclaim_idle_ms: int = field(default_factory=lambda: _env_int("RECLAIM_IDLE_MS", 300000))
    sweep_idle_ms: int = field(default_factory=lambda: _env_int("SWEEP_IDLE_MS", 900000))
    maintenance_interval_s: int = field(default_factory=lambda: _env_int("MAINTENANCE_INTERVAL_S", 300))


@dataclass
class GateConfig:
    """Per-device smoothing/suppression — ported from the GCP inference gate,
    simplified for 5-second bursts (one burst == 5 s of audio)."""

    threshold: float = field(default_factory=lambda: _env_float("THRESHOLD", 0.5))
    # Seconds of over-threshold audio in the window to fire a candidate. One 5s
    # burst over threshold = 5 s, so the default fires on a single strong burst;
    # raise to 10 to require two consecutive.
    min_seconds_over: float = field(default_factory=lambda: _env_float("MIN_SECONDS_OVER", 5.0))
    score_buffer_size: int = field(default_factory=lambda: _env_int("SCORE_BUFFER_SIZE", 6))
    suppression_window_seconds: int = field(
        # 30 s (was 60, changed 2026-07-11): denser re-fires while a drone stays
        # in range gives the tracker more vertices per pass.
        default_factory=lambda: _env_int("SUPPRESSION_WINDOW_SECONDS", 30)
    )
    state_ttl_seconds: int = field(default_factory=lambda: _env_int("STATE_TTL_SECONDS", 300))
    # Pre-scoring loudness floor (dBFS). DROPPED by default (2026-06-21): -120 is
    # below the int16 noise floor (~-90 dBFS) so NOTHING is floored — every burst
    # reaches YAMNet. The old -50 dropped real Shaw drones at RANGE: faint flybys
    # sit near the noise floor (~-55 dBFS, often quieter than the ambient bed), so
    # they were skipped BEFORE scoring and never became candidates. This matches
    # the live detector (DETECTOR_RMS_FLOOR_DBFS=-120) so a rebuild can't revert to
    # -50. Set a finite value (e.g. -50) to re-enable the near-silence FP guard
    # (trades quiet-room FP suppression against losing faint long-range drones).
    rms_floor_dbfs: float = field(default_factory=lambda: _env_float("RMS_FLOOR_DBFS", -120.0))
    # Minimum burst sample rate (Hz) this detector will score. 0 = accept all.
    # Set to 16000 on the Specter (16 kHz) branch so 8 kHz Shaw/QST bursts sharing
    # `audio_bursts` are skipped (the 8 kHz branch handles them via audio_bursts_8k).
    min_sample_rate: int = field(default_factory=lambda: _env_int("MIN_SAMPLE_RATE", 0))


@dataclass
class PrimaryConfig:
    """Primary detector. ``model``: angels-envy (YAMNet head, 16k) or kilo
    (Kilo Lani spectrogram CNN, 8k). ``mode``: auto (real if TF+model present,
    else mock) / real / mock."""

    model: str = field(default_factory=lambda: _env("PRIMARY_MODEL", "angels-envy"))
    mode: str = field(default_factory=lambda: _env("PRIMARY_MODE", "auto"))
    model_path: str = field(
        default_factory=lambda: _env("AE_MODEL_PATH", "models/drone_classifier_binary.keras")
    )
    target_rate: int = field(default_factory=lambda: _env_int("AE_TARGET_RATE", 16000))
    # Kilo Lani (spectrogram CNN). 8 kHz input; log-power normalized (x-mu)/sigma.
    kilo_model_path: str = field(
        default_factory=lambda: _env("KILO_MODEL_PATH", "models/Kilo_Lani_v9_APR202026.keras")
    )
    kilo_mu: float = field(default_factory=lambda: _env_float("KILO_SPEC_MU", -14.0))
    kilo_sigma: float = field(default_factory=lambda: _env_float("KILO_SPEC_SIGMA", 8.5))
    kilo_method: str = field(default_factory=lambda: _env("KILO_METHOD", "mean"))  # mean|max
    # Thrifty (OWA/Shahed) — ONNX YAMNet, 256-mel. Selected with PRIMARY_MODEL=thrifty
    # for the OWA deployment, which also sets SOURCE_STREAM=audio_bursts_owa (its
    # own ring). Site→ring routing happens at INGEST, not here.
    thrifty_model_path: str = field(
        default_factory=lambda: _env("THRIFTY_MODEL_PATH", "models/thrifty_1.4.3.40.onnx")
    )


@dataclass
class Config:
    redis: RedisConfig = field(default_factory=RedisConfig)
    gate: GateConfig = field(default_factory=GateConfig)
    primary: PrimaryConfig = field(default_factory=PrimaryConfig)
    model_name: str = field(default_factory=lambda: _env("MODEL_NAME", "angels-envy"))
    # "Triple Oak" = the Angels Envy build with the pre-scoring RMS loudness
    # floor (rms_floor_dbfs) — the variant name, stamped on detections (like the
    # validator's "ganon-v6p"). Plain "angels-envy"/"clean" is the floor-less
    # predecessor.
    model_version: str = field(default_factory=lambda: _env("MODEL_VERSION", "triple-oak"))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
