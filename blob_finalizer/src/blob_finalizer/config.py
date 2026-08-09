"""Configuration for bounded Blob-source download and decoding.

The defaults are deliberately conservative about memory while still allowing
multi-hour, multi-channel government recordings.  The compressed source and
expanded WAV have independent limits: accepting a small ZIP must never imply
accepting an arbitrarily large expansion.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


_MIB = 1024 * 1024
_GIB = 1024 * _MIB


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    return default if value is None else int(value)


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    return default if value is None else float(value)


@dataclass(frozen=True)
class SourceConfig:
    """Resource and validation bounds for one immutable source generation."""

    # Azure's downloader normally yields 4 MiB chunks.  We reject a downloader
    # that violates this contract instead of silently accepting an unbounded
    # allocation from a replacement implementation.
    download_chunk_bytes: int = 4 * _MIB
    spool_memory_bytes: int = 8 * _MIB
    # A 2-vCPU Azure Container App has 8 GiB of ephemeral storage shared by
    # the container.  Keep enough headroom for the image writable layer,
    # recovery metadata, and transient encoder output while the source ZIP is
    # spooled to disk.
    max_source_bytes: int = 6 * _GIB

    # A valid feed packet is exactly one metadata JSON document and one WAV.
    max_zip_members: int = 2
    max_expanded_bytes: int = 64 * _GIB
    max_compression_ratio: float = 200.0
    max_metadata_bytes: int = 1 * _MIB

    # PCM is decoded one interval at a time, but libsndfile still allocates an
    # ``interval_frames x channels`` ndarray for each read.  Explicit format
    # and block ceilings keep a corrupt WAV header/metadata value from turning
    # one otherwise bounded ZIP into a multi-GiB allocation.
    max_sample_rate_hz: int = 192_000
    max_channels: int = 32
    max_interval_pcm_bytes: int = 64 * _MIB
    # Decoded PCM retained in one canonical device partition. The shared
    # publisher can simultaneously hold the prior revision, incoming audio,
    # and their re-encoded union; compressed FLAC bytes are bounded separately.
    max_archive_pcm_bytes: int = 256 * _MIB
    # Retained FLAC intervals for all channels in the current archive window
    # share one worker process until publication.
    max_hour_working_set_bytes: int = 512 * _MIB

    burst_seconds: float = 5.0
    live_window_ms: int = 30 * 60 * 1000
    max_future_skew_ms: int = 5 * 60 * 1000

    def __post_init__(self) -> None:
        positive_ints = {
            "download_chunk_bytes": self.download_chunk_bytes,
            "spool_memory_bytes": self.spool_memory_bytes,
            "max_source_bytes": self.max_source_bytes,
            "max_zip_members": self.max_zip_members,
            "max_expanded_bytes": self.max_expanded_bytes,
            "max_metadata_bytes": self.max_metadata_bytes,
            "max_sample_rate_hz": self.max_sample_rate_hz,
            "max_channels": self.max_channels,
            "max_interval_pcm_bytes": self.max_interval_pcm_bytes,
            "max_archive_pcm_bytes": self.max_archive_pcm_bytes,
            "max_hour_working_set_bytes": self.max_hour_working_set_bytes,
            "live_window_ms": self.live_window_ms,
        }
        for name, value in positive_ints.items():
            if value <= 0:
                raise ValueError(f"{name} must be positive")
        if self.max_zip_members < 2:
            raise ValueError("max_zip_members must allow the JSON and WAV members")
        if self.max_source_bytes < self.download_chunk_bytes:
            raise ValueError("max_source_bytes must be at least one download chunk")
        if self.max_compression_ratio < 1:
            raise ValueError("max_compression_ratio must be at least 1")
        if self.burst_seconds <= 0:
            raise ValueError("burst_seconds must be positive")
        if self.max_future_skew_ms < 0:
            raise ValueError("max_future_skew_ms cannot be negative")

    @classmethod
    def from_env(cls, prefix: str = "FINALIZER_") -> "SourceConfig":
        """Load source limits from environment variables.

        Keeping this construction side-effect free makes the decoder usable by
        tests, migration tools, and the worker without importing receiver.py.
        """

        defaults = cls()
        return cls(
            download_chunk_bytes=_env_int(
                prefix + "DOWNLOAD_CHUNK_BYTES", defaults.download_chunk_bytes
            ),
            spool_memory_bytes=_env_int(
                prefix + "SPOOL_MEMORY_BYTES", defaults.spool_memory_bytes
            ),
            max_source_bytes=_env_int(
                prefix + "MAX_SOURCE_BYTES", defaults.max_source_bytes
            ),
            max_zip_members=_env_int(
                prefix + "MAX_ZIP_MEMBERS", defaults.max_zip_members
            ),
            max_expanded_bytes=_env_int(
                prefix + "MAX_EXPANDED_BYTES", defaults.max_expanded_bytes
            ),
            max_compression_ratio=_env_float(
                prefix + "MAX_COMPRESSION_RATIO", defaults.max_compression_ratio
            ),
            max_metadata_bytes=_env_int(
                prefix + "MAX_METADATA_BYTES", defaults.max_metadata_bytes
            ),
            max_sample_rate_hz=_env_int(
                prefix + "MAX_SAMPLE_RATE_HZ", defaults.max_sample_rate_hz
            ),
            max_channels=_env_int(
                prefix + "MAX_CHANNELS", defaults.max_channels
            ),
            max_interval_pcm_bytes=_env_int(
                prefix + "MAX_INTERVAL_PCM_BYTES",
                defaults.max_interval_pcm_bytes,
            ),
            max_archive_pcm_bytes=_env_int(
                prefix + "MAX_ARCHIVE_PCM_BYTES",
                defaults.max_archive_pcm_bytes,
            ),
            max_hour_working_set_bytes=_env_int(
                prefix + "MAX_HOUR_WORKING_SET_BYTES",
                defaults.max_hour_working_set_bytes,
            ),
            burst_seconds=_env_float(
                prefix + "BURST_SECONDS", defaults.burst_seconds
            ),
            live_window_ms=_env_int(
                prefix + "LIVE_WINDOW_MS", defaults.live_window_ms
            ),
            max_future_skew_ms=_env_int(
                prefix + "MAX_FUTURE_SKEW_MS", defaults.max_future_skew_ms
            ),
        )
