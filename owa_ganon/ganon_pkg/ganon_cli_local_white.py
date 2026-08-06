#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import copy
import csv
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.patches import Rectangle
from scipy.io import wavfile

try:
    from data_loader import load_ndc_data, NDC_AVAILABLE, NDC_IMPORT_ERROR
except Exception as _ndc_exc:  # pragma: no cover
    load_ndc_data = None  # type: ignore
    NDC_AVAILABLE = False  # type: ignore
    NDC_IMPORT_ERROR = str(_ndc_exc)  # type: ignore
from scipy.signal import butter, filtfilt, hilbert
from ganon_cli_pipeline import run_labeled_json_dir_cli, run_qst_chunk_pipeline_cli
from ganon_cli_runtime import load_runtime_context
from ganon_cli_detection_modes import (
    configure_detection_mode_helpers,
    configure_detection_mode_logging,
    run_detection_pipeline,
    run_labeled_json_chunk_spectrogram_export,
)

try:
    import joblib
except ImportError:  # pragma: no cover
    joblib = None  # type: ignore

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

_DETECTION_VERBOSE_ENV = "GANON_DETECTION_VERBOSE"


def _detection_verbose_logs() -> bool:
    v = os.environ.get(_DETECTION_VERBOSE_ENV, "").strip().lower()
    return v in ("1", "true", "yes", "on")


def _dvprint(*args: Any, **kwargs: Any) -> None:
    if _detection_verbose_logs():
        print(*args, **kwargs)


def _chunk_label(chunk_idx: int | None) -> str:
    return f"chunk={int(chunk_idx)}" if chunk_idx is not None else "chunk=?"


def _log_detector_config(ctx: "RuntimeContext", args: argparse.Namespace, *, chunk_mode: bool, effective_chunk_source: str) -> None:
    if not _detection_verbose_logs():
        return
    dc = ctx.detection_config or {}
    tc = ctx.template_chunking_cfg or {}
    _dvprint(
        "[DETECT CONFIG] "
        f"source_kind={ctx.source_kind} chunk_mode={chunk_mode} effective_chunk_source={effective_chunk_source}"
    )
    _dvprint(
        "[DETECT CONFIG] "
        f"threshold_mode={dc.get('threshold_mode', 'percentile')} "
        f"high_threshold={float(dc.get('high_threshold', 99.5)):.6g} "
        f"low_threshold={float(dc.get('low_threshold', 98.0)):.6g} "
        f"max_detections_per_template={int(getattr(args, 'max_detections_per_template', 0) or 0)}"
    )
    _dvprint(
        "[DETECT CONFIG] "
        f"min_duration={float(dc.get('min_duration', 0.0)):.6g} "
        f"max_duration={float(dc.get('max_duration', 1e6)):.6g} "
        f"min_bandwidth={float(dc.get('min_bandwidth', 0.0)):.6g} "
        f"max_bandwidth={float(dc.get('max_bandwidth', 1e6)):.6g} "
        f"summary_min_bandwidth_hz={float(dc.get('summary_min_bandwidth_hz', 0.0)):.6g} "
        f"summary_max_bandwidth_hz={float(dc.get('summary_max_bandwidth_hz', 1e6)):.6g} "
        f"max_summary_threshold={float(dc.get('max_summary_threshold', 0.0)):.6g} "
        f"reject_gaps={bool(dc.get('reject_gaps', False))}"
    )
    _dvprint(
        "[DETECT CONFIG] "
        f"run_features={bool(dc.get('run_features', True))} "
        f"min_consecutive_chunks={int(dc.get('min_consecutive_chunks', 1))} "
        f"stop_after_first_summary_json={bool(dc.get('stop_after_first_summary_json', False))}"
    )
    _dvprint(
        "[CHUNK CONFIG] "
        f"enabled={bool(tc.get('enabled', False))} "
        f"chunk_duration_seconds={float(tc.get('chunk_duration_seconds', 0.0) or 0.0):.6g} "
        f"pad_wav_with_zeros={bool(tc.get('pad_wav_with_zeros', False))} "
        f"pad_seconds_each_side={float(tc.get('pad_seconds_each_side', 27.5) or 0.0):.6g} "
        f"chunk_source={str(tc.get('chunk_source', 'loaded_wav'))!r}"
    )


def _log_template_response_summary(template_responses: dict[str, Any] | None, chunk_idx: int | None) -> None:
    if not _detection_verbose_logs():
        return
    if not template_responses:
        _dvprint(f"[TEMPLATE RESPONSES] {_chunk_label(chunk_idx)} none")
        return
    names = sorted(str(k) for k in template_responses.keys())
    preview = ", ".join(names[:8])
    if len(names) > 8:
        preview += f", ... (+{len(names) - 8} more)"
    _dvprint(f"[TEMPLATE RESPONSES] {_chunk_label(chunk_idx)} n_templates={len(names)} names=[{preview}]")


configure_detection_mode_logging(
    log_detector_config=_log_detector_config,
    log_template_response_summary=_log_template_response_summary,
    dvprint=_dvprint,
    detection_verbose_logs=_detection_verbose_logs,
    chunk_label=_chunk_label,
)

def _finite_stats(arr: Any) -> tuple[float, float, float, int, int] | None:
    a = np.asarray(arr, dtype=float)
    if a.size == 0:
        return None
    finite = a[np.isfinite(a)]
    if finite.size == 0:
        return None
    return (
        float(np.min(finite)),
        float(np.max(finite)),
        float(np.mean(finite)),
        int(finite.size),
        int(a.size),
    )



def _log_waveform_stats(label: str, arr: Any, *, chunk_idx: int | None, sample_rate: float | None = None) -> None:
    if not _detection_verbose_logs():
        return
    a = np.asarray(arr, dtype=float)
    if a.size == 0:
        _dvprint(f"[{label}] {_chunk_label(chunk_idx)} empty")
        return
    finite = a[np.isfinite(a)]
    if finite.size == 0:
        _dvprint(f"[{label}] {_chunk_label(chunk_idx)} no finite values")
        return
    msg = (
        f"[{label}] {_chunk_label(chunk_idx)}: n={a.size} "
        f"min={float(np.min(finite)):.6g} max={float(np.max(finite)):.6g} "
        f"mean={float(np.mean(finite)):.6g} std={float(np.std(finite)):.6g} "
        f"absmax={float(np.max(np.abs(finite))):.6g}"
    )
    try:
        zero_frac = float(np.sum(a == 0.0)) / float(a.size)
        msg += f" zero_frac={zero_frac:.6g}"
    except Exception:
        pass
    if sample_rate is not None and sample_rate > 0:
        msg += f" duration_s={float(a.size) / float(sample_rate):.6g}"
    _dvprint(msg)


def _waveform_md5(arr: Any) -> str:
    a = np.asarray(arr)
    if a.size == 0:
        return "empty"
    aa = np.ascontiguousarray(a)
    return hashlib.md5(aa.view(np.uint8).tobytes()).hexdigest()


def _log_chunk_identity(
    *,
    chunk_idx: int | None,
    start_sample: int | None,
    end_sample: int | None,
    pad_samples: int | None,
    sample_rate: float | None,
    real_signal_chunk: Any,
    signal_chunk: Any,
) -> None:
    if not _detection_verbose_logs():
        return
    msg = (
        f"[CHUNK IDENTITY] {_chunk_label(chunk_idx)} "
        f"start_sample={start_sample if start_sample is not None else 'NA'} "
        f"end_sample={end_sample if end_sample is not None else 'NA'} "
        f"pad_samples={pad_samples if pad_samples is not None else 'NA'}"
    )
    if sample_rate is not None and sample_rate > 0 and start_sample is not None and end_sample is not None:
        msg += (
            f" start_sec={float(start_sample)/float(sample_rate):.6g}"
            f" end_sec={float(end_sample)/float(sample_rate):.6g}"
        )
    msg += (
        f" real_md5={_waveform_md5(real_signal_chunk)}"
        f" signal_md5={_waveform_md5(signal_chunk)}"
    )
    _dvprint(msg)

def _log_response_matrix_stats(label: str, arr: Any, *, chunk_idx: int | None, high_threshold: float | None = None, low_threshold: float | None = None) -> None:
    if not _detection_verbose_logs():
        return
    stats = _finite_stats(arr)
    if stats is None:
        _dvprint(f"[RESPONSE STATS] {_chunk_label(chunk_idx)} {label}: no finite values")
        return
    vmin, vmax, vmean, nfinite, ntotal = stats
    msg = (
        f"[RESPONSE STATS] {_chunk_label(chunk_idx)} {label}: "
        f"shape={tuple(np.asarray(arr).shape)} min={vmin:.6g} max={vmax:.6g} mean={vmean:.6g} "
        f"finite={nfinite}/{ntotal}"
    )
    if high_threshold is not None:
        try:
            n_hi = int(np.sum(np.asarray(arr, dtype=float) >= float(high_threshold)))
            msg += f" ge_high={n_hi}"
        except Exception:
            pass
    if low_threshold is not None:
        try:
            n_lo = int(np.sum(np.asarray(arr, dtype=float) >= float(low_threshold)))
            msg += f" ge_low={n_lo}"
        except Exception:
            pass
    _dvprint(msg)


def _log_candidate_accept(cand: SummaryCandidate) -> None:
    if not _detection_verbose_logs():
        return
    _dvprint(
        "[SUMMARY ACCEPT] "
        f"chunk={int(cand.chunk_idx)} t={float(cand.start_seconds):.3f}-{float(cand.end_seconds):.3f}s "
        f"f={float(cand.min_freq):.1f}-{float(cand.max_freq):.1f}Hz "
        f"corr={float(cand.correlation):.6g} platform={cand.platform} "
        f"raw_count={int(cand.summary_raw_detection_count)} prob_tp={cand.prob_tp if cand.prob_tp is not None else 'NA'}"
    )


_tp_model_bundle_cache_by_path: dict[str, dict[str, Any]] = {}
_tp_cascade_state_local = threading.local()


def _tp_cascade_set_last(state: dict[str, str] | None) -> None:
    _tp_cascade_state_local.last = state


def _tp_cascade_get_last() -> dict[str, str] | None:
    v = getattr(_tp_cascade_state_local, "last", None)
    return dict(v) if isinstance(v, dict) else None


def _load_dotenv_simple(env_path: Path) -> None:
    if not env_path.is_file():
        return
    try:
        with open(env_path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                if not key:
                    continue
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                if key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass


def _load_local_dotenv() -> None:
    """Load ``.env`` next to this script (optional ``python-dotenv``)."""
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(env_path, override=False)
    except ImportError:
        _load_dotenv_simple(env_path)


_load_local_dotenv()


@dataclass
class HarmonicSpec:
    name: str
    color: str
    ranges: list[tuple[float, float]]


@dataclass
class SummaryCandidate:
    chunk_idx: int
    start_seconds: float
    end_seconds: float
    min_freq: float
    max_freq: float
    correlation: float
    station: str
    network: str
    channel: str
    features: dict[str, float]
    platform: str = "thing"
    prob_tp: float | None = None
    prob_tp_stage1: float | None = None
    prob_tp_stage2: float | None = None
    summary_raw_detection_count: int = 0
    summary_threshold_fill_percentage: float | None = None
    summary_threshold_above_count: int | None = None
    summary_threshold_total_cell_count: int | None = None
    individual_detections: list[dict[str, Any]] | None = None
    harmonic_family_metadata: dict[str, Any] | None = None
    outside_summary_detections: list[dict[str, Any]] | None = None
    car_band_overlapping_detection_count: int = 0
    outside_summary_below_car_filter_freq_max_hz_count: int = 0
    spectrogram_render: dict[str, Any] | None = None


@dataclass
class SummaryRejectionStats:
    """Track reasons why summary detections were rejected."""
    total_attempts: int = 0
    rejected_min_freq: int = 0
    rejected_summary_box_min_freq: int = 0
    rejected_summary_box_max_freq: int = 0
    rejected_min_bandwidth: int = 0
    rejected_max_bandwidth: int = 0
    rejected_hz_gap: int = 0
    rejected_max_summary_threshold: int = 0
    passed: int = 0

    # Track actual values and thresholds for most recent rejections
    last_min_freq_value: float | None = None
    last_min_freq_threshold: float | None = None
    last_summary_box_min_freq_value: float | None = None
    last_summary_box_min_freq_threshold: float | None = None
    last_summary_box_max_freq_value: float | None = None
    last_summary_box_max_freq_threshold: float | None = None
    last_min_bandwidth_value: float | None = None
    last_min_bandwidth_threshold: float | None = None
    last_max_bandwidth_value: float | None = None
    last_max_bandwidth_threshold: float | None = None
    last_hz_gap_value: float | None = None
    last_hz_gap_range: tuple[float, float] | None = None
    last_max_summary_correlation_value: float | None = None
    last_max_summary_threshold: float | None = None

    def record_attempt(self) -> None:
        self.total_attempts += 1

    def record_min_freq_reject(self, min_freq: float, threshold: float) -> None:
        self.rejected_min_freq += 1
        self.last_min_freq_value = min_freq
        self.last_min_freq_threshold = threshold

    def record_summary_box_min_freq_reject(self, min_freq: float, threshold: float) -> None:
        self.rejected_summary_box_min_freq += 1
        self.last_summary_box_min_freq_value = min_freq
        self.last_summary_box_min_freq_threshold = threshold

    def record_summary_box_max_freq_reject(self, max_freq: float, threshold: float) -> None:
        self.rejected_summary_box_max_freq += 1
        self.last_summary_box_max_freq_value = max_freq
        self.last_summary_box_max_freq_threshold = threshold

    def record_min_bandwidth_reject(self, bandwidth: float, threshold: float) -> None:
        self.rejected_min_bandwidth += 1
        self.last_min_bandwidth_value = bandwidth
        self.last_min_bandwidth_threshold = threshold

    def record_max_bandwidth_reject(self, bandwidth: float, threshold: float) -> None:
        self.rejected_max_bandwidth += 1
        self.last_max_bandwidth_value = bandwidth
        self.last_max_bandwidth_threshold = threshold

    def record_hz_gap_reject(self, gap: float, threshold_range: tuple[float, float]) -> None:
        self.rejected_hz_gap += 1
        self.last_hz_gap_value = gap
        self.last_hz_gap_range = threshold_range

    def record_max_summary_threshold_reject(self, corr: float, threshold: float) -> None:
        self.rejected_max_summary_threshold += 1
        self.last_max_summary_correlation_value = corr
        self.last_max_summary_threshold = threshold

    def record_pass(self) -> None:
        self.passed += 1

    def get_rejection_rate(self) -> float:
        if self.total_attempts == 0:
            return 0.0
        return (self.total_attempts - self.passed) / self.total_attempts * 100

    def print_summary(self, station: str = "UNK") -> None:
        """Print a summary of rejection statistics."""
        if self.total_attempts == 0:
            print("\n[SUMMARY FILTER STATS {station}] No detection attempts")
            return

        rejection_rate = self.get_rejection_rate()
        print("\n" + "="*70)
        print("[SUMMARY FILTER STATISTICS]")
        print("="*70)
        print(f"Total summary detection attempts: {self.total_attempts}")
        print(f"Passed all filters: {self.passed} ({100 - rejection_rate:.1f}%)")
        print(f"Overall rejection rate: {rejection_rate:.1f}%")
        print("\nRejection breakdown:")
        if self.rejected_min_freq > 0:
            pct = self.rejected_min_freq / self.total_attempts * 100
            msg = f"  • Min frequency filter: {self.rejected_min_freq} ({pct:.1f}%)"
            if self.last_min_freq_value is not None and self.last_min_freq_threshold is not None:
                msg += f"\n    Last: {self.last_min_freq_value:.1f} Hz > threshold {self.last_min_freq_threshold:.1f} Hz"
                msg += f"\n    → Set summary_low_freq_max_hz to at least {self.last_min_freq_value:.1f} Hz"
            print(msg)
        if self.rejected_summary_box_min_freq > 0:
            pct = self.rejected_summary_box_min_freq / self.total_attempts * 100
            msg = f"  • Summary box min-freq floor: {self.rejected_summary_box_min_freq} ({pct:.1f}%)"
            if self.last_summary_box_min_freq_value is not None and self.last_summary_box_min_freq_threshold is not None:
                msg += f"\n    Last: {self.last_summary_box_min_freq_value:.1f} Hz < threshold {self.last_summary_box_min_freq_threshold:.1f} Hz"
                msg += f"\n    → Set summary_box_min_hz to {self.last_summary_box_min_freq_value:.1f} Hz or lower"
            print(msg)
        if self.rejected_summary_box_max_freq > 0:
            pct = self.rejected_summary_box_max_freq / self.total_attempts * 100
            msg = f"  • Summary box max-freq ceiling: {self.rejected_summary_box_max_freq} ({pct:.1f}%)"
            if self.last_summary_box_max_freq_value is not None and self.last_summary_box_max_freq_threshold is not None:
                msg += f"\n    Last: {self.last_summary_box_max_freq_value:.1f} Hz > threshold {self.last_summary_box_max_freq_threshold:.1f} Hz"
                msg += f"\n    → Set summary_box_max_hz to {self.last_summary_box_max_freq_value:.1f} Hz or higher"
            print(msg)
        if self.rejected_min_bandwidth > 0:
            pct = self.rejected_min_bandwidth / self.total_attempts * 100
            msg = f"  • Min bandwidth filter: {self.rejected_min_bandwidth} ({pct:.1f}%)"
            if self.last_min_bandwidth_value is not None and self.last_min_bandwidth_threshold is not None:
                msg += f"\n    Last: {self.last_min_bandwidth_value:.1f} Hz < threshold {self.last_min_bandwidth_threshold:.1f} Hz"
                msg += f"\n    → Set summary_min_bandwidth_hz to {self.last_min_bandwidth_value:.1f} Hz or lower"
            print(msg)
        if self.rejected_max_bandwidth > 0:
            pct = self.rejected_max_bandwidth / self.total_attempts * 100
            msg = f"  • Max bandwidth filter: {self.rejected_max_bandwidth} ({pct:.1f}%)"
            if self.last_max_bandwidth_value is not None and self.last_max_bandwidth_threshold is not None:
                msg += f"\n    Last: {self.last_max_bandwidth_value:.1f} Hz > threshold {self.last_max_bandwidth_threshold:.1f} Hz"
                msg += f"\n    → Set summary_max_bandwidth_hz to {self.last_max_bandwidth_value:.1f} Hz or higher"
            print(msg)
        if self.rejected_hz_gap > 0:
            pct = self.rejected_hz_gap / self.total_attempts * 100
            msg = f"  • Hz gap filter: {self.rejected_hz_gap} ({pct:.1f}%)"
            if self.last_hz_gap_value is not None and self.last_hz_gap_range is not None:
                lo, hi = self.last_hz_gap_range
                msg += f"\n    Last: {self.last_hz_gap_value:.1f} Hz outside range [{lo:.1f}, {hi:.1f}] Hz"
                msg += f"\n    → Adjust summary_raw_detection_largest_hz_gap range to include {self.last_hz_gap_value:.1f} Hz"
            print(msg)
        if self.rejected_max_summary_threshold > 0:
            pct = self.rejected_max_summary_threshold / self.total_attempts * 100
            msg = f"  • Max summary correlation filter: {self.rejected_max_summary_threshold} ({pct:.1f}%)"
            if self.last_max_summary_correlation_value is not None and self.last_max_summary_threshold is not None:
                msg += f"\n    Last: {self.last_max_summary_correlation_value:.4f} < threshold {self.last_max_summary_threshold:.4f}"
                msg += f"\n    → Set max_summary_threshold to {self.last_max_summary_correlation_value:.4f} or lower"
            print(msg)
        print("="*70 + "\n")


@dataclass
class RuntimeContext:
    signal: np.ndarray
    sample_rate: float
    start_time: datetime
    duration_seconds: float
    station: str
    network: str
    channel: str
    decimation_factor: int
    window_seconds: float
    overlap_percent: float
    vertical_whiten: bool
    horizontal_whiten: bool
    spectrogram_config: dict[str, Any]
    template_chunking_cfg: dict[str, Any]
    detection_config: dict[str, Any]
    template_bank: dict[str, np.ndarray]
    roi_seconds: tuple[float, float] | None
    source_kind: str
    source_wav: str | None
    source_wav_dir: str | None
    detection_config_path: Path | None = None
    rejection_stats: SummaryRejectionStats = field(default_factory=SummaryRejectionStats)


# -----------------------------
# Argument and config helpers
# -----------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run GANON detections from the command line and emit summary JSON detections.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=r"""
Examples
--------
Directory of timestamped chunk WAVs (forces chunked detection; filenames are sorted by UTC
start parsed from each name). Expected pattern (see parse_standard_wav_filename):

  network.station.channel.YYYYMMDD_HHMMSS[_microseconds][.duration].wav

Example (two 8 s chunks, same sample rate, mono):

  python3 ganon_cli_v4.py \
    --wav-dir ./my_chunk_wavs \
    --template-bank ./templates.npz \
    --detection-config ./detection_config.json \
    --module-root . \
    --config ./ganon_main_config.json \
    --output-dir ./summary_detections_wavdir

Optional: stitch all chunks to one WAV for debugging

  python3 ganon_cli_v4.py \
    --wav-dir ./my_chunk_wavs \
    --template-bank ./templates.npz \
    --detection-config ./detection_config.json \
    --module-root . \
    --output-dir ./summary_detections_wavdir \
    --save-combined-wav ./debug_combined.wav

Paths are examples; point --template-bank / --detection-config / --config at your real files.
""",
    )
    src = parser.add_mutually_exclusive_group(required=False)
    src.add_argument("--wav", help="Path to input WAV file")
    src.add_argument("--ndc", action="store_true", help="Load waveform from NDC database (station/channel/time window)")
    src.add_argument(
        "--wav-dir",
        help="Directory of *.wav chunk files (timestamped names; see Examples in --help)",
    )
    src.add_argument(
        "--qst",
        action="store_true",
        help="Fetch WAV from QST API (requires --qst-source-id, station, channel, start/end UTC)",
    )
    src.add_argument(
        "--iei",
        action="store_true",
        help="Fetch waveform audio from IEI using CLI args and/or config iei_defaults/template_chunking.iei",
    )
    parser.add_argument(
        "--labeled-json-dir",
        default=None,
        help=(
            "Directory of summary-style JSONs. Only rows with HumanLabel TP or FP are processed: "
            "read StartTime and EndTime, take midpoint, fetch QST audio for midpoint ± "
            "(see --labeled-qst-half-window-seconds). QST source id: --qst-source-id / --source-id / "
            "env QST_SOURCE_ID, or SourceId in each JSON; "
            "Station/Channel from each JSON if present else --qst-station/--qst-channel. "
            "Parallelism: --labeled-json-max-workers (0 = auto)."
        ),
    )

    qst = parser.add_argument_group("QST API (use with --qst; secret: QST_CLIENT_SECRET or GANON_QST_CLIENT_SECRET)")
    qst.add_argument(
        "--qst-keycloak-url",
        default=os.environ.get("QST_KEYCLOAK_URL", "https://auth.project-argos.com"),
        help="Keycloak base URL (token endpoint under /realms/qst/...)",
    )
    qst.add_argument(
        "--qst-api-base",
        default=os.environ.get("QST_API_BASE", "https://qst.project-argos.com"),
        help="QST API base URL",
    )
    qst.add_argument(
        "--qst-client-id",
        default=os.environ.get("QST_CLIENT_ID", "qst-api"),
        help="OAuth client_id for client_credentials",
    )
    qst.add_argument(
        "--qst-source-id",
        "--source-id",
        "--source_id",
        default=None,
        metavar="ID",
        help=(
            "QST ``source_id`` query parameter for /api/v1/audio (which ingest/catalog to read). "
            "Same as --source-id / --source_id. "
            "Optional if QST_SOURCE_ID or GANON_QST_SOURCE_ID is set; with --labeled-json-dir each "
            "JSON may instead set SourceId (or source_id)."
        ),
    )
    qst.add_argument("--qst-station", default=None, help="Station code")
    qst.add_argument("--qst-channel", default=None, help="Channel name")
    qst.add_argument(
        "--qst-start-utc",
        default=None,
        help="Window start UTC (ISO), e.g. 2026-04-15T19:00:00Z",
    )
    qst.add_argument(
        "--qst-end-utc",
        default=None,
        help="Window end UTC (ISO)",
    )
    qst.add_argument(
        "--qst-human-label",
        default=None,
        metavar="TP|FP",
        help=(
            "Optional: set HumanLabel on each emitted summary detection JSON for this QST run "
            "(plain --qst or --qst-chunk-pipeline). Map row labels from --qst-chunk-map-file override this when present."
        ),
    )
    qst.add_argument(
        "--qst-timeout",
        type=float,
        default=120.0,
        help="HTTP timeout in seconds for token and audio requests",
    )
    qst.add_argument(
        "--labeled-qst-half-window-seconds",
        type=float,
        default=4.0,
        help="With --labeled-json-dir, QST window is [midpoint − this, midpoint + this] in seconds (default ±4 s).",
    )
    qst.add_argument(
        "--labeled-json-max-workers",
        type=int,
        default=0,
        help=(
            "With --labeled-json-dir: run this many label JSON jobs at once (ThreadPoolExecutor; overlaps QST I/O). "
            "0 = auto: min(16, max(4, 2×CPU), number of files). 1 = strictly sequential."
        ),
    )
    qst.add_argument(
        "--labeled-json-export-chunk-spectrograms",
        action="store_true",
        help=(
            "With --labeled-json-dir: skip detection; compute one whitened spectrogram for the whole QST clip "
            "(chunk_idx=0; not split by template_chunking / WAV tiling), save NPZ + sidecar JSON "
            "(StartTime/EndTime/Station/Channel/Network, HumanLabel, SpectrogramNpz, times_sec_from_clip_start "
            "in NPZ) for training data."
        ),
    )
    qst.add_argument(
        "--labeled-json-export-include-raw-sxx",
        action="store_true",
        help="With --labeled-json-export-chunk-spectrograms, also store raw_sxx_db in each chunk NPZ.",
    )
    qst.add_argument(
        "--qst-chunk-pipeline",
        action="store_true",
        help=(
            "With --qst: run many QST fetch + detection passes. Default: split "
            "[--qst-start-utc .. --qst-end-utc] into fixed segments (--qst-chunk-seconds, default 8 s). "
            "If --qst-chunk-map-file is set, each map row is one pass (same windows as run_qst_batch_from_map.py). "
            "Template chunking follows --config (same as plain --qst) unless --qst-pipeline-disable-template-chunking. "
            "Writes summary JSONs to --output-dir; optional WAV under --qst-pipeline-wav-dir. "
            "Parallelism: --qst-pipeline-max-workers."
        ),
    )
    qst.add_argument(
        "--qst-chunk-map-file",
        default=None,
        help=(
            "With --qst-chunk-pipeline: pipe-delimited map with header "
            "source_wav_path|station|channel|start_time_utc|end_time_utc "
            "[|human_label] (same as run_qst_batch_from_map.py). Optional sixth column TP/FP sets HumanLabel on JSON. "
            "Each data row is one QST window (row times + station + channel). "
            "When set, --qst-start-utc/--qst-end-utc and --qst-station/--qst-channel are not required "
            "(times and sensor come from the map)."
        ),
    )
    qst.add_argument(
        "--qst-pipeline-disable-template-chunking",
        action="store_true",
        help=(
            "With --qst-chunk-pipeline: force template_chunking off on each fetched segment (legacy short-segment "
            "mode). Default follows --config so behavior matches plain --qst / batch map runs on the same clip length."
        ),
    )
    qst.add_argument(
        "--qst-pipeline-wav-dir",
        default=None,
        help=(
            "With --qst-chunk-pipeline: optional output directory for per-segment mono WAV files "
            "(standard naming). If omitted, no WAV files are saved."
        ),
    )
    qst.add_argument(
        "--qst-chunk-seconds",
        type=float,
        default=8.0,
        help="With --qst-chunk-pipeline: segment length in seconds (default 8).",
    )
    qst.add_argument(
        "--qst-pipeline-max-workers",
        type=int,
        default=0,
        help=(
            "With --qst-chunk-pipeline: parallel QST fetch+detection segment jobs (ThreadPoolExecutor). "
            "1 = sequential. 0 = auto (several concurrent segments; inner chunk process pools shrink so "
            "total load stays bounded). N>1 = exactly N segment threads. Override inner cap with "
            "GANON_CHUNK_DETECTION_WORKERS as usual."
        ),
    )
    qst.add_argument(
        "--qst-filename-network",
        default=None,
        help="With --qst-chunk-pipeline: network token in saved WAV filenames (default UNK). Dots become underscores.",
    )

    iei = parser.add_argument_group("IEI waveform API (use with --iei)")
    iei.add_argument("--iei-api", default=None, help="IEI API base URL; falls back to config iei_defaults/template_chunking.iei")
    iei.add_argument("--iei-username", default=None, help="IEI username; falls back to env/config")
    iei.add_argument("--iei-password", default=None, help="IEI password; falls back to env/config")
    iei.add_argument("--iei-station", default=None, help="Station/device id; falls back to config")
    iei.add_argument("--iei-channel", default=None, help="Sensor/channel id; falls back to config")
    iei.add_argument("--iei-mission", default=None, help="Mission/group (e.g. NYX or GAL); falls back to config")
    iei.add_argument("--iei-start-utc", default=None, help="IEI window start UTC (ISO)")
    iei.add_argument("--iei-end-utc", default=None, help="IEI window end UTC (ISO)")

    ndc = parser.add_argument_group("NDC database (use with --ndc)")
    ndc.add_argument("--ndc-connection-string", default=None, help="Database connection string; falls back to config.database.connection_string")
    ndc.add_argument("--ndc-css-table", default=None, help="CSS wfdisc table name; falls back to config.database.css_table or wfdisc")
    ndc.add_argument("--ndc-station", "--station", default=None, help="Station code; falls back to config.ndc_defaults.station")
    ndc.add_argument("--ndc-channel", "--channel", default=None, help="Channel code; falls back to config.ndc_defaults.channel")
    ndc.add_argument("--ndc-start-time", "--start-time", default=None, help="Start time \"YYYY-MM-DD HH:MM:SS\"; falls back to config.ndc_defaults.start_time")
    ndc.add_argument("--ndc-duration-seconds", "--duration-seconds", "--duration", type=float, default=None, help="Duration in seconds; falls back to config.ndc_defaults.duration_seconds")
    ndc.add_argument("--ndc-fetch-duration-seconds", type=float, default=None, help="Optional longer NDC fetch duration in seconds. When set (> duration), fetch this much once, then process using the normal chunk duration/detection chunking. Defaults to disabled for backward compatibility.")

    parser.add_argument("--template-bank", required=True, help="Path to .npz template bank")
    parser.add_argument("--detection-config", required=True, help="Path to detection config JSON")
    parser.add_argument(
        "--config",
        default=None,
        help="GANON main config JSON (spectrogram, template_chunking, …). Used for all modes including --qst-chunk-pipeline; if omitted, built-in defaults apply.",
    )
    parser.add_argument("--output-dir", default="summary_detections", help="Output directory for summary JSONs")
    parser.add_argument("--module-root", default=".", help="Directory containing GANON project modules")
    parser.add_argument("--max-detections-per-template", type=int, default=500)
    parser.add_argument("--max-workers", type=int, default=0, help="0 = auto")
    parser.add_argument("--roi-start-utc", default=None, help="Optional ROI start time in UTC, e.g. 2026-01-01T00:00:00")
    parser.add_argument("--roi-end-utc", default=None, help="Optional ROI end time in UTC, e.g. 2026-01-01T00:05:00")
    parser.add_argument("--save-combined-wav", default=None, help="Optional output path for combined directory WAV")
    parser.add_argument("--save-combined-spectrogram-npz", default=None, help="Optional output path for combined spectrogram NPZ")
    parser.add_argument("--save-stitched-spectrogram-npz", default=None, help="Optional output path for stitched chunk spectrogram NPZ")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument(
        "--detection-verbose",
        action="store_true",
        help=(
            "Extra TP-model / detection diagnostics on stderr (equivalent to environment variable "
            f"{_DETECTION_VERBOSE_ENV}=1). Unlike --verbose, this targets _dvprint / [TP MODEL] tracing."
        ),
    )
    parser.add_argument(
        "--emit-summary-json-despite-tp-threshold",
        action="store_true",
        help=(
            "When TP model bundle gate(s) are configured "
            "(legacy tp_model_bundle_path/tp_model_path or cascade tp_model_stage1_* + tp_model_stage2_*), "
            "still write summary detection JSON if P(TP) is below the active threshold; "
            "ProbTP in the JSON is the score from the last evaluated stage. "
            "If scoring fails (missing bundle, joblib error, etc.), the candidate is still omitted."
        ),
    )
    args = parser.parse_args()
    if bool(getattr(args, "detection_verbose", False)):
        os.environ[_DETECTION_VERBOSE_ENV] = "1"
    labeled_dir = getattr(args, "labeled_json_dir", None) and str(getattr(args, "labeled_json_dir", "")).strip()
    qst_pipe = bool(getattr(args, "qst_chunk_pipeline", False))
    if qst_pipe and labeled_dir:
        parser.error("--qst-chunk-pipeline cannot be used with --labeled-json-dir")
    if qst_pipe:
        args.qst = True
    if labeled_dir:
        setattr(args, "labeled_json_dir", labeled_dir)
        # Labeled mode uses QST per file; treat as QST for shared option groups / pipeline banners.
        args.qst = True
    elif args.qst:
        missing: list[str] = []
        if not resolve_qst_source_id(args):
            missing.append("--qst-source-id (or QST_SOURCE_ID / GANON_QST_SOURCE_ID)")
        map_path = (str(getattr(args, "qst_chunk_map_file", None) or "")).strip()
        if map_path:
            setattr(args, "qst_chunk_map_file", map_path)
        use_pipe_map = bool(qst_pipe and map_path)
        if qst_pipe and not use_pipe_map:
            wavd = getattr(args, "qst_pipeline_wav_dir", None) and str(getattr(args, "qst_pipeline_wav_dir")).strip()
            if float(getattr(args, "qst_chunk_seconds", 8.0) or 0.0) <= 0.0:
                parser.error(
                    "--qst-chunk-seconds must be > 0 when using --qst-chunk-pipeline without --qst-chunk-map-file"
                )
        if not use_pipe_map:
            if not (args.qst_station and str(args.qst_station).strip()):
                missing.append("--qst-station")
            if not (args.qst_channel and str(args.qst_channel).strip()):
                missing.append("--qst-channel")
            if not (args.qst_start_utc and str(args.qst_start_utc).strip()):
                missing.append("--qst-start-utc")
            if not (args.qst_end_utc and str(args.qst_end_utc).strip()):
                missing.append("--qst-end-utc")
        if missing:
            parser.error("with --qst, required: " + ", ".join(missing))
    elif args.iei:
        pass

    n_src = sum(
        [
            bool(args.wav and str(args.wav).strip()),
            bool(args.wav_dir and str(args.wav_dir).strip()),
            bool(args.qst) and not bool(labeled_dir),
            bool(args.iei),
            bool(args.ndc),
            bool(labeled_dir),
        ]
    )
    if n_src == 0:
        parser.error("Specify exactly one of: --wav, --wav-dir, --qst, --ndc, --labeled-json-dir")
    if n_src > 1:
        parser.error("Use only one of: --wav, --wav-dir, --qst, --ndc, --labeled-json-dir")
    _qhl_raw = getattr(args, "qst_human_label", None)
    _qhl = (str(_qhl_raw).strip() if _qhl_raw is not None else "").strip()
    if _qhl:
        u = _qhl.upper()
        if u not in ("TP", "FP"):
            parser.error("--qst-human-label must be TP or FP")
        setattr(args, "qst_human_label", u)
    else:
        setattr(args, "qst_human_label", None)
    return args


def load_json(path: str | Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def human_label_tp_fp(raw: Any) -> str | None:
    """Return ``TP`` or ``FP`` (uppercase) if labeled for training-style JSONs; else None."""
    if raw is None:
        return None
    s = str(raw).strip().upper()
    return s if s in ("TP", "FP") else None


def parse_json_iso_datetime(raw: Any) -> datetime:
    if raw is None:
        raise ValueError("missing datetime field")
    s = str(raw).strip()
    if not s:
        raise ValueError("empty datetime")
    return parse_qst_iso_utc(s)


def resolve_qst_source_id(args: argparse.Namespace, record: dict[str, Any] | None = None) -> str:
    """
    Value sent as ``source_id`` to QST audio API.

    Precedence when ``record`` is set (labeled JSON): JSON ``SourceId`` / ``source_id`` / …,
    then CLI ``--qst-source-id``, then ``QST_SOURCE_ID`` / ``GANON_QST_SOURCE_ID``.
    """
    if record is not None:
        for key in ("SourceId", "QstSourceId", "source_id", "qst_source_id"):
            v = record.get(key)
            if v is not None and str(v).strip():
                return str(v).strip()
    cli = (str(getattr(args, "qst_source_id", None) or "").strip())
    if cli:
        return cli
    return (os.environ.get("QST_SOURCE_ID") or os.environ.get("GANON_QST_SOURCE_ID") or "").strip()


def load_main_config(path: str | None) -> dict[str, Any]:
    if path is None:
        return {
            "spectrogram": {
                "default_decimation": 1,
                "default_window_seconds": 0.25,
                "default_overlap_percent": 90,
                "vertical_whiten": False,
                "horizontal_whiten": False,
                "default_colormap": "viridis",
            },
            "template_chunking": {
                "enabled": False,
                "chunk_duration_seconds": 5.0,
                "pad_wav_with_zeros": False,
                "pad_seconds_each_side": 27.5,
                "chunk_source": "loaded_wav",
            },
        }
    return load_json(path)


def parse_standard_wav_filename(path: str) -> dict[str, Any] | None:
    """Match ganon10.py: optional microsec is exactly six digits; datetime has no microsecond bump."""
    name = Path(path).name
    pattern = re.compile(
        r"^(?P<network>[^.]+)\.(?P<station>[^.]+)\.(?P<channel>[^.]+)\."
        r"(?P<date>\d{8})_(?P<time>\d{6})(?:_(?P<microsec>\d{6}))?"
        r"(?:\.(?P<duration>[0-9]+(?:\.[0-9]+)?(?:sec|min)))?\.wav$",
        re.IGNORECASE,
    )
    m = pattern.match(name)
    if not m:
        return None
    dt = datetime.strptime(m.group("date") + m.group("time"), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    return {
        "network": m.group("network"),
        "station": m.group("station"),
        "channel": m.group("channel"),
        "start_time": dt,
        "duration_label": m.group("duration"),
    }


def _sanitize_wav_name_component(s: str) -> str:
    """``network.station.channel`` segments must not contain dots (see ``parse_standard_wav_filename``)."""
    t = (s or "").strip().replace(".", "_")
    return t if t else "UNK"


def _format_standard_wav_duration_label(seconds: float) -> str:
    s = float(seconds)
    if s >= 59.5:
        mins = s / 60.0
        if abs(mins - round(mins)) <= 0.05:
            return f"{int(round(mins))}min"
    text = f"{s:.4f}".rstrip("0").rstrip(".")
    return f"{text}sec"


def build_standard_wav_filename_for_save(
    network: str,
    station: str,
    channel: str,
    start_time: datetime,
    duration_seconds: float,
) -> str:
    """
    ``network.station.channel.YYYYMMDD_HHMMSS[_microsec].duration.wav`` — same convention as
    ``parse_standard_wav_filename`` / ``ganon10.build_standard_wav_filename_for_save``.
    """
    st = start_time.astimezone(timezone.utc)
    date_time = st.strftime("%Y%m%d_%H%M%S")
    micro = int(getattr(st, "microsecond", 0) or 0)
    net = _sanitize_wav_name_component(network)
    sta = _sanitize_wav_name_component(station)
    cha = _sanitize_wav_name_component(channel)
    dur = _format_standard_wav_duration_label(duration_seconds)
    mid = f"{net}.{sta}.{cha}.{date_time}"
    if micro:
        mid += f"_{micro:06d}"
    mid += f".{dur}"
    return mid + ".wav"


def iter_qst_pipeline_windows(
    t0_global: datetime, t1_global: datetime, chunk_seconds: float
) -> list[tuple[int, datetime, datetime]]:
    """Non-overlapping [t0, t1) windows from t0_global up to t1_global."""
    out: list[tuple[int, datetime, datetime]] = []
    if t1_global <= t0_global or chunk_seconds <= 0:
        return out
    cur = t0_global
    idx = 0
    step = timedelta(seconds=float(chunk_seconds))
    while cur < t1_global:
        nxt = min(cur + step, t1_global)
        if nxt <= cur:
            break
        out.append((idx, cur, nxt))
        idx += 1
        cur = nxt
    return out


def _normalize_map_header_cell(col: str) -> str:
    return col.strip().lower()


def read_qst_chunk_map_windows(path: Path) -> list[tuple[str, str, str, datetime, datetime, str]]:
    """
    Same pipe-delimited layout as ``run_qst_batch_from_map.py`` / ``qst_wav_path_time_map.txt``.

    Returns rows as ``(source_wav_path, station, channel, t0, t1, human_label)`` with UTC datetimes.
    ``human_label`` is ``\"\"``, ``\"TP\"``, or ``\"FP\"`` (optional sixth map column).
    """
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        raise FileNotFoundError(str(p))
    with open(p, newline="", encoding="utf-8") as f:
        reader = csv.reader(f, delimiter="|")
        all_rows = list(reader)
    if not all_rows:
        raise RuntimeError(f"Map file is empty: {p}")
    header = [_normalize_map_header_cell(c) for c in all_rows[0]]
    wanted = ["source_wav_path", "station", "channel", "start_time_utc", "end_time_utc"]
    if len(header) < len(wanted) or any(h != w for h, w in zip(header[: len(wanted)], wanted)):
        raise RuntimeError(
            "Unexpected map header. Expected first columns: "
            "source_wav_path | station | channel | start_time_utc | end_time_utc"
        )
    has_human_label = len(header) >= 6 and header[5] == "human_label"
    if len(header) >= 6 and not has_human_label:
        raise RuntimeError(
            "Unexpected map header: if a 6th column is present it must be named human_label "
            f"(got {header[5]!r})"
        )
    out: list[tuple[str, str, str, datetime, datetime, str]] = []
    for i, raw in enumerate(all_rows[1:], start=2):
        if not raw:
            continue
        cols = [c.strip() for c in raw]
        if len(cols) < 5:
            raise RuntimeError(f"Bad map row {i}: expected ≥5 columns, got {len(cols)}")
        src, sta, cha, t0s, t1s = cols[:5]
        lab = ""
        if has_human_label:
            lab = cols[5].strip().upper() if len(cols) >= 6 else ""
            if lab and lab not in ("TP", "FP"):
                raw = cols[5] if len(cols) >= 6 else ""
                raise RuntimeError(f"Bad map row {i}: human_label must be TP, FP, or empty (got {raw!r})")
        if not src:
            continue
        out.append(
            (
                str(src),
                str(sta),
                str(cha),
                parse_qst_iso_utc(str(t0s)),
                parse_qst_iso_utc(str(t1s)),
                lab,
            )
        )
    return out


def parse_harmonic_spec(text: str) -> HarmonicSpec | None:
    text = text.strip()
    if not text:
        return None
    parsed = ast.literal_eval(text)
    if not isinstance(parsed, list) or not parsed:
        raise ValueError("Harmonics Allowed must be a non-empty list")
    first = parsed[0]
    if not isinstance(first, (list, tuple)) or len(first) < 3:
        raise ValueError('Harmonics Allowed must look like [["name", "color", [min1, max1], ...]]')
    name = str(first[0])
    color = str(first[1])
    ranges: list[tuple[float, float]] = []
    for item in first[2:]:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("Each harmonic band must be [min_freq, max_freq]")
        lo = float(item[0])
        hi = float(item[1])
        if hi < lo:
            lo, hi = hi, lo
        ranges.append((lo, hi))
    if not ranges:
        raise ValueError("Harmonics Allowed must include at least one frequency band")
    return HarmonicSpec(name=name, color=color, ranges=ranges)


def parse_cli_utc(value: str | None) -> datetime | None:
    if value is None:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def parse_qst_iso_utc(text: str) -> datetime:
    text = text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_qst_utc_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_qst_audio_core(
    t0: datetime,
    t1: datetime,
    *,
    station: str,
    channel: str,
    source_id: str,
    keycloak_url: str,
    client_id: str,
    api_base: str,
    timeout: float,
    secret: str,
    verbose: bool = True,
) -> tuple[np.ndarray, float, datetime, float, str, str, str]:
    """Download WAV for [t0, t1] (UTC) and return normalized mono float signal (same as CLI QST path)."""
    try:
        import requests
    except ImportError as exc:
        raise RuntimeError('Install "requests" for --qst (pip install requests).') from exc

    if t1 <= t0:
        raise RuntimeError("QST: end time must be after start time")

    station = str(station).strip()
    channel = str(channel).strip()
    src = str(source_id).strip()
    kc = str(keycloak_url).strip().rstrip("/")
    cid = str(client_id).strip()
    api_base = str(api_base).strip().rstrip("/")
    t0_utc = format_qst_utc_z(t0)
    t1_utc = format_qst_utc_z(t1)

    if verbose:
        print("[QST] Request parameters:")
        print(f"[QST]   source_id={src!r}")
        print(f"[QST]   station={station!r}")
        print(f"[QST]   channel={channel!r}")
        print(f"[QST]   start_time={t0_utc}")
        print(f"[QST]   end_time={t1_utc}")
        print(f"[QST]   keycloak_url={kc}/realms/qst/protocol/openid-connect/token")
        print(f"[QST]   audio_url={api_base}/api/v1/audio")
        print("[QST] Requesting access token...")

    tok_timeout = min(120.0, timeout)
    resp = requests.post(
        f"{kc}/realms/qst/protocol/openid-connect/token",
        data={
            "grant_type": "client_credentials",
            "client_id": cid,
            "client_secret": secret,
        },
        timeout=tok_timeout,
    )
    resp.raise_for_status()
    token = str(resp.json()["access_token"])
    if verbose:
        print("[QST] Token acquired. Downloading audio...")

    resp = requests.get(
        f"{api_base}/api/v1/audio",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "audio/wav",
        },
        params={
            "source_id": src,
            "station": station,
            "channel": channel,
            "start_time": format_qst_utc_z(t0),
            "end_time": format_qst_utc_z(t1),
        },
        timeout=timeout,
    )
    if resp.status_code != 200:
        detail = (resp.text or "").strip().replace("\n", " ")[:1500]
        msg = f"QST HTTP {resp.status_code}"
        if resp.status_code == 404:
            msg += (
                " (no audio or wrong URL/params; check station, channel, time range, and API base)"
            )
        if detail:
            msg += f" | {detail}"
        raise RuntimeError(msg)

    fs, data = wavfile.read(io.BytesIO(resp.content))
    if data.size == 0:
        raise RuntimeError("QST: empty WAV")

    if data.ndim > 1:
        data = data.mean(axis=1)
    data = data.astype(np.float64)
    peak = float(np.max(np.abs(data)))
    if peak > 0:
        data = data / peak

    sample_rate = float(fs)
    duration_seconds = float(len(data) / sample_rate)
    network = ""
    if verbose:
        print(
            f"[QST] Download OK: samples={len(data)} sample_rate={sample_rate:.3f}Hz "
            f"duration={duration_seconds:.3f}s"
        )
    return data, sample_rate, t0, duration_seconds, station, network, channel


def _resolve_ndc_inputs(args: argparse.Namespace, main_cfg: dict[str, Any]) -> tuple[str, str, str, str, str, float]:
    db_cfg = main_cfg.get("database", {}) if isinstance(main_cfg, dict) else {}
    ndc_defaults = main_cfg.get("ndc_defaults", {}) if isinstance(main_cfg, dict) else {}

    def _pick_str(*vals: Any) -> str:
        for v in vals:
            if v is None:
                continue
            s = str(v).strip()
            if s:
                return s
        return ""

    connection_string = _pick_str(getattr(args, "ndc_connection_string", None), db_cfg.get("connection_string", ""))
    css_table = _pick_str(getattr(args, "ndc_css_table", None), db_cfg.get("css_table", "wfdisc"), "wfdisc") or "wfdisc"
    station = _pick_str(getattr(args, "ndc_station", None), getattr(args, "iei_station", None), ndc_defaults.get("station", ""))
    channel = _pick_str(getattr(args, "ndc_channel", None), getattr(args, "iei_channel", None), ndc_defaults.get("channel", ""))
    start_time_str = _pick_str(getattr(args, "ndc_start_time", None), getattr(args, "iei_start_utc", None), ndc_defaults.get("start_time", ""))
    dur_raw = getattr(args, "ndc_duration_seconds", None)
    if dur_raw is None:
        iei_start = _pick_str(getattr(args, "iei_start_utc", None))
        iei_end = _pick_str(getattr(args, "iei_end_utc", None))
        if iei_start and iei_end:
            try:
                dur_raw = (parse_qst_iso_utc(iei_end) - parse_qst_iso_utc(iei_start)).total_seconds()
            except Exception:
                dur_raw = None
    if dur_raw is None:
        dur_raw = ndc_defaults.get("duration_seconds", None)
    duration_seconds = float(dur_raw) if dur_raw is not None and str(dur_raw).strip() != "" else 0.0
    return connection_string, css_table, station, channel, start_time_str, duration_seconds


def load_ndc_signal(args: argparse.Namespace, main_cfg: dict[str, Any]) -> tuple[np.ndarray, float, datetime, float, str, str, str]:
    if not NDC_AVAILABLE or load_ndc_data is None:
        raise RuntimeError(f"NDC support not available: {NDC_IMPORT_ERROR}")

    connection_string, css_table, station, channel, start_time_str, duration_seconds = _resolve_ndc_inputs(args, main_cfg)
    fetch_duration_seconds = getattr(args, "ndc_fetch_duration_seconds", None)
    if fetch_duration_seconds is not None and str(fetch_duration_seconds).strip() != "":
        fetch_duration_seconds = float(fetch_duration_seconds)
        if fetch_duration_seconds > 0.0:
            duration_seconds = max(float(duration_seconds), fetch_duration_seconds)
    missing: list[str] = []
    if not connection_string:
        missing.append("--ndc-connection-string (or config.database.connection_string)")
    if not station:
        missing.append("--ndc-station (or config.ndc_defaults.station)")
    if not channel:
        missing.append("--ndc-channel (or config.ndc_defaults.channel)")
    if not start_time_str:
        missing.append("--ndc-start-time (or config.ndc_defaults.start_time)")
    if duration_seconds <= 0.0:
        missing.append("--ndc-duration-seconds > 0 (or config.ndc_defaults.duration_seconds)")
    if missing:
        raise RuntimeError("with --ndc, required: " + ", ".join(missing))

    data, fs, start_time, duration = load_ndc_data(
        connection_string, css_table, station, channel, start_time_str, float(duration_seconds)
    )
    if data is None:
        raise RuntimeError(f"Failed to load NDC data for {station}.{channel}")
    return np.asarray(data), float(fs), start_time, float(duration), station, "", channel


def _resolve_iei_inputs(args: argparse.Namespace, main_cfg: dict[str, Any]) -> tuple[str, str, str, str, str, str, str]:
    tmpl = main_cfg.get("template_chunking", {}) if isinstance(main_cfg, dict) else {}
    iei_cfg = tmpl.get("iei", {}) if isinstance(tmpl.get("iei", {}), dict) else {}
    iei_defaults = main_cfg.get("iei_defaults", {}) if isinstance(main_cfg, dict) else {}

    def _pick(*vals: Any) -> str:
        for v in vals:
            if v is None:
                continue
            s = str(v).strip()
            if s:
                return s
        return ""

    api = _pick(getattr(args, "iei_api", None), iei_cfg.get("api"), tmpl.get("iei_api"), iei_defaults.get("api"), iei_defaults.get("base_url_test"))
    username = _pick(getattr(args, "iei_username", None), iei_cfg.get("username"), tmpl.get("iei_username"), iei_defaults.get("username"))
    password = _pick(getattr(args, "iei_password", None), iei_cfg.get("password"), tmpl.get("iei_password"), iei_defaults.get("password"))
    station = _pick(getattr(args, "iei_station", None), getattr(args, "ndc_station", None), iei_cfg.get("station"), tmpl.get("iei_station"), iei_defaults.get("station"))
    channel = _pick(getattr(args, "iei_channel", None), getattr(args, "ndc_channel", None), iei_cfg.get("channel"), tmpl.get("iei_channel"), iei_defaults.get("channel"))
    mission = _pick(getattr(args, "iei_mission", None), iei_cfg.get("mission"), tmpl.get("iei_mission"), iei_defaults.get("mission")) or "PM"
    start_utc = _pick(getattr(args, "iei_start_utc", None), getattr(args, "ndc_start_time", None), iei_cfg.get("start_time_utc"), tmpl.get("iei_start_time_utc"), iei_defaults.get("start_time"))
    end_utc = _pick(getattr(args, "iei_end_utc", None), iei_cfg.get("end_time_utc"), tmpl.get("iei_end_time_utc"), iei_defaults.get("end_time"))
    if not end_utc:
        ndc_dur = getattr(args, "ndc_duration_seconds", None)
        if ndc_dur is not None and start_utc:
            try:
                end_utc = format_qst_utc_z(parse_qst_iso_utc(start_utc) + timedelta(seconds=float(ndc_dur)))
            except Exception:
                end_utc = ""
    return api, username, password, station, channel, mission, start_utc, end_utc


def _resolve_iei_connection_details(main_cfg: dict[str, Any], mission: str, username: str | None, password: str | None) -> tuple[str, str | None, str | None]:
    mission_upper = str(mission or "").strip().upper()
    iei_defaults = main_cfg.get("iei_defaults", {}) if isinstance(main_cfg, dict) else {}
    env_user = (os.environ.get("XXXX") or "").strip()
    env_pass = (os.environ.get("XXXX") or "").strip()
    env_gal_user = (os.environ.get("XXXX") or "").strip()
    env_gal_pass = (os.environ.get("XXXX") or "").strip()
    cfg_user = str(iei_defaults.get("username", "") or "").strip()
    cfg_pass = str(iei_defaults.get("password", "") or "").strip()
    base_test = str(iei_defaults.get("base_url_test", "https://xx-xxxx.xx.xx.xxx") or "https://xx-xxxx.xxxxx.xx.xxx").strip()
    base_gal = str(iei_defaults.get("base_url_gal", "https://xx.xxxx.xx.xxx") or "https://xx.xxxxx.xx.xxx").strip()
    resolved_user = (username or "").strip() or env_user or cfg_user
    resolved_pass = (password or "").strip() or env_pass or cfg_pass
    if mission_upper == "GAL":
        resolved_user = env_gal_user or resolved_user
        resolved_pass = env_gal_pass or resolved_pass
        return base_gal, resolved_user or None, resolved_pass or None
    return base_test, resolved_user or None, resolved_pass or None


def _build_iei_audio_url(base_url: str, station: str, channel: str, mission: str, t0: datetime, t1: datetime) -> str:
    starttime = t0.astimezone(timezone.utc).strftime("%Y-%m-%dT%H%%3A%M%%3A%S")
    endtime = t1.astimezone(timezone.utc).strftime("%Y-%m-%dT%H%%3A%M%%3A%S")
    return (
        f"{base_url.rstrip('/')}"
        f"/rest/waveform/audio/1/dataselect/query?starttime={starttime}&endtime={endtime}"
        f"&type=PS&p.group={str(mission).strip().upper()}&p.device_id={station}&sensor_id={channel}&padding=true"
    )


def fetch_iei_audio_to_signal(args: argparse.Namespace, main_cfg: dict[str, Any]) -> tuple[np.ndarray, float, datetime, float, str, str, str]:
    try:
        import requests
        from requests.auth import HTTPBasicAuth
    except ImportError as exc:
        raise RuntimeError('Install "requests" for --iei (pip install requests).') from exc

    api, username, password, station, channel, mission, start_utc, end_utc = _resolve_iei_inputs(args, main_cfg)
    missing: list[str] = []
    if not station:
        missing.append("--iei-station or config iei station")
    if not channel:
        missing.append("--iei-channel or config iei channel")
    if not start_utc:
        missing.append("--iei-start-utc or config iei start time")
    if not end_utc:
        missing.append("--iei-end-utc or config iei end time")
    if missing:
        raise RuntimeError("with --iei, required: " + ", ".join(missing))

    t0 = parse_qst_iso_utc(str(start_utc))
    t1 = parse_qst_iso_utc(str(end_utc))
    if t1 <= t0:
        raise RuntimeError("IEI: end time must be after start time")

    base_url, resolved_user, resolved_pass = _resolve_iei_connection_details(main_cfg, mission, username or None, password or None)
    if api:
        base_url = str(api).strip().rstrip("/")
    if not resolved_user or not resolved_pass:
        raise RuntimeError("IEI: username/password required (CLI, env, or config iei_defaults)")

    url = _build_iei_audio_url(base_url, station, channel, mission, t0, t1)
    print("[IEI] Request parameters:")
    print(f"[IEI]   mission={str(mission).strip().upper()!r}")
    print(f"[IEI]   station={station!r}")
    print(f"[IEI]   channel={channel!r}")
    print(f"[IEI]   start_time={format_qst_utc_z(t0)}")
    print(f"[IEI]   end_time={format_qst_utc_z(t1)}")
    print(f"[IEI]   url={url}")

    resp = requests.get(url, auth=HTTPBasicAuth(resolved_user, resolved_pass), verify=False, timeout=120)
    if resp.status_code != 200:
        detail = (resp.text or "").strip().replace("\n", " ")[:1500]
        msg = f"IEI HTTP {resp.status_code}"
        if detail:
            msg += f" | {detail}"
        raise RuntimeError(msg)

    fs, data = wavfile.read(io.BytesIO(resp.content))
    data = np.asarray(data)
    if data.size == 0:
        raise RuntimeError("IEI: empty WAV")
    if data.ndim > 1:
        data = data.mean(axis=1)
    if np.issubdtype(data.dtype, np.integer):
        max_abs = np.iinfo(data.dtype).max
        data = data.astype(np.float32) / float(max_abs if max_abs else 1)
    else:
        data = data.astype(np.float32, copy=False)
    peak = float(np.max(np.abs(data))) if data.size else 0.0
    if peak > 0.0:
        data = data / peak

    sample_rate = float(fs)
    duration_seconds = float(len(data) / sample_rate)
    network = str(mission).strip().upper()
    return data, sample_rate, t0, duration_seconds, station, network, channel


def fetch_qst_audio_to_signal(args: argparse.Namespace) -> tuple[np.ndarray, float, datetime, float, str, str, str]:
    """
    Download WAV from QST ``/api/v1/audio`` and normalize like ``data_loader.load_wav_file``.
    """
    secret = (os.environ.get("QST_CLIENT_SECRET") or os.environ.get("GANON_QST_CLIENT_SECRET", "")).strip()
    if not secret:
        raise RuntimeError("Set QST_CLIENT_SECRET or GANON_QST_CLIENT_SECRET (or use a .env file next to ganon_cli_v4.py).")

    station = str(args.qst_station).strip()
    channel = str(args.qst_channel).strip()
    src = resolve_qst_source_id(args)
    t0 = parse_qst_iso_utc(str(args.qst_start_utc))
    t1 = parse_qst_iso_utc(str(args.qst_end_utc))
    return fetch_qst_audio_core(
        t0,
        t1,
        station=station,
        channel=channel,
        source_id=src,
        keycloak_url=str(args.qst_keycloak_url),
        client_id=str(args.qst_client_id),
        api_base=str(args.qst_api_base),
        timeout=float(args.qst_timeout),
        secret=secret,
    )


def compute_time_roi_seconds(
    roi_start_utc: str | None,
    roi_end_utc: str | None,
    data_start_time: datetime,
    data_duration_seconds: float,
) -> tuple[float, float] | None:
    if roi_start_utc is None and roi_end_utc is None:
        return None
    if roi_start_utc is None or roi_end_utc is None:
        raise ValueError("Both --roi-start-utc and --roi-end-utc must be provided together")

    start_dt = parse_cli_utc(roi_start_utc)
    end_dt = parse_cli_utc(roi_end_utc)
    if end_dt <= start_dt:
        raise ValueError("--roi-end-utc must be later than --roi-start-utc")

    roi_start_s = (start_dt - data_start_time).total_seconds()
    roi_end_s = (end_dt - data_start_time).total_seconds()
    roi_start_s = max(0.0, roi_start_s)
    roi_end_s = min(float(data_duration_seconds), roi_end_s)
    if roi_end_s <= roi_start_s:
        raise ValueError("ROI time window does not overlap the data")
    return roi_start_s, roi_end_s


# -----------------------------
# Signal/spectrogram helpers
# -----------------------------

# -----------------------------
# Directory WAV helpers
# -----------------------------

def sorted_wav_files_from_dir(chunk_dir: str | Path) -> list[Path]:
    p = Path(chunk_dir)
    if not p.exists() or not p.is_dir():
        raise FileNotFoundError(f"Invalid WAV directory: {p}")
    wav_files = sorted(p.glob("*.wav"))
    if not wav_files:
        raise FileNotFoundError(f"No .wav files found in {p}")

    parsed_items: list[tuple[datetime, Path]] = []
    fallback_items: list[Path] = []
    for wf in wav_files:
        meta = parse_standard_wav_filename(str(wf))
        if meta is not None and meta.get("start_time") is not None:
            parsed_items.append((meta["start_time"], wf))
        else:
            fallback_items.append(wf)
    parsed_items.sort(key=lambda x: x[0])
    fallback_items.sort(key=lambda x: x.name.lower())
    return [item[1] for item in parsed_items] + fallback_items


def load_wav_data_with_meta(load_wav_file_fn, wav_path: str | Path) -> tuple[np.ndarray, float, datetime | None, float, dict[str, Any]]:
    data, fs, start_time, duration = load_wav_file_fn(str(wav_path))
    if data is None:
        raise RuntimeError(f"Failed to load WAV file: {wav_path}")
    meta = parse_standard_wav_filename(str(wav_path)) or {}
    if meta.get("start_time") is not None:
        start_time = meta["start_time"]
    return np.asarray(data), float(fs), start_time, float(duration), meta


def combine_directory_wavs(load_wav_file_fn, wav_dir: str | Path) -> tuple[np.ndarray, float, datetime, float, str, str, str]:
    wav_files = sorted_wav_files_from_dir(wav_dir)
    entries: list[tuple[int, np.ndarray, Path, datetime, dict[str, Any]]] = []
    first_start: datetime | None = None
    sample_rate_ref: float | None = None
    network = ""
    station = ""
    channel = ""

    for wav_path in wav_files:
        data, fs, start_time, _, meta = load_wav_data_with_meta(load_wav_file_fn, wav_path)
        if start_time is None:
            raise RuntimeError(f"Could not determine start time for {wav_path}")
        if sample_rate_ref is None:
            sample_rate_ref = fs
        elif fs != sample_rate_ref:
            raise RuntimeError(f"Sample rate mismatch in directory WAVs: {fs} != {sample_rate_ref}")
        if first_start is None:
            first_start = start_time
            network = str(meta.get("network", ""))
            station = str(meta.get("station", ""))
            channel = str(meta.get("channel", ""))
        start_offset_sec = (start_time - first_start).total_seconds()
        start_sample = int(round(start_offset_sec * sample_rate_ref))
        entries.append((start_sample, data.astype(np.float32, copy=False), Path(wav_path), start_time, meta))

    if not entries or sample_rate_ref is None or first_start is None:
        raise RuntimeError("No valid WAVs found in directory")

    max_end = max(start_sample + len(data) for start_sample, data, _, _, _ in entries)
    combined = np.zeros(max_end, dtype=np.float32)
    for start_sample, data, _, _, _ in entries:
        combined[start_sample:start_sample + len(data)] = data

    duration_seconds = len(combined) / float(sample_rate_ref)
    return combined, float(sample_rate_ref), first_start, duration_seconds, station, network, channel


def _wav_frame_count_and_fs(path: Path, load_wav_file_fn) -> tuple[int, float]:
    """PCM WAV frame count + sample rate from the stdlib header; float/IEEE WAV falls back to a full read."""
    import wave

    try:
        with wave.open(str(path), "rb") as wf:
            fs = float(wf.getframerate())
            n = int(wf.getnframes())
            if fs <= 0.0:
                raise ValueError("invalid framerate")
            return n, fs
    except Exception:
        data, fs, _st, _dur = load_wav_file_fn(str(path))
        if data is None:
            raise RuntimeError(f"Failed to read WAV file: {path}")
        arr = np.asarray(data)
        return int(arr.shape[0]), float(fs)


def probe_wav_directory_for_context(load_wav_file_fn, wav_dir: str | Path) -> tuple[np.ndarray, float, datetime, float, str, str, str]:
    """
    Metadata-only directory load for chunked ``wav_directory`` mode.

    Avoids ``combine_directory_wavs`` (one giant float32 buffer), which can OOM on large
    tile directories. Per-chunk work still loads each file in ``build_chunk_tasks_from_wav_dir``.
    """
    wav_files = sorted_wav_files_from_dir(wav_dir)
    first_path = Path(wav_files[0])
    meta_first = parse_standard_wav_filename(str(first_path)) or {}

    if meta_first.get("start_time") is not None:
        first_start: datetime = meta_first["start_time"]
        n0, fs_ref = _wav_frame_count_and_fs(first_path, load_wav_file_fn)
    else:
        data0, fs_raw, st0, _dur0 = load_wav_file_fn(str(first_path))
        if data0 is None or st0 is None:
            raise RuntimeError(f"Could not determine start time for {first_path}")
        first_start = st0
        arr0 = np.asarray(data0)
        n0 = int(arr0.shape[0])
        fs_ref = float(fs_raw)

    network = str(meta_first.get("network", ""))
    station = str(meta_first.get("station", ""))
    channel = str(meta_first.get("channel", ""))

    max_end_sample = 0
    for idx, wav_path in enumerate(wav_files):
        p = Path(wav_path)
        meta = parse_standard_wav_filename(str(p)) or {}
        if meta.get("start_time") is not None:
            st = meta["start_time"]
            if idx == 0:
                n_i, fs_i = n0, fs_ref
            else:
                n_i, fs_i = _wav_frame_count_and_fs(p, load_wav_file_fn)
        else:
            data, fs_i, st, _dur = load_wav_file_fn(str(p))
            if data is None or st is None:
                raise RuntimeError(f"Could not determine start time for {p}")
            n_i = int(np.asarray(data).shape[0])
            fs_i = float(fs_i)
        if abs(fs_i - fs_ref) > 1e-6:
            raise RuntimeError(f"Sample rate mismatch in directory WAVs: {fs_i} != {fs_ref}")
        start_sample = int(round((st - first_start).total_seconds() * fs_ref))
        max_end_sample = max(max_end_sample, start_sample + n_i)

    duration_seconds = max_end_sample / float(fs_ref)
    placeholder = np.zeros(1, dtype=np.float32)
    print(
        f"[WAV-DIR] Context without full stitch: {len(wav_files)} file(s), "
        f"timeline ~{duration_seconds:.1f}s (ctx.signal is a placeholder; chunks load each WAV).",
        flush=True,
    )
    return placeholder, float(fs_ref), first_start, float(duration_seconds), station, network, channel


def save_combined_wav(path: str | None, signal: np.ndarray, sample_rate: float) -> None:
    if not path:
        return
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    data = np.asarray(signal)
    if data.dtype not in (np.int16, np.int32, np.uint8, np.float32):
        if np.issubdtype(data.dtype, np.integer):
            data = data.astype(np.int16)
        else:
            data = data.astype(np.float32)
    wavfile.write(str(out), int(sample_rate), data)


# -----------------------------
# Features and filters
# -----------------------------

# Omitted from TP-model input and summary JSON (spectrogram summary stats only).
# ``summary_raw_detection_largest_hz_gap`` is merged into the feature dict before scoring.
_FEATURES_OMITTED_FROM_TP_MODEL_AND_JSON: frozenset[str] = frozenset(
    {"max_correlation", "mean_correlation", "correlation_std", "ProfileFeatures_0_1000_128"}
)


def _finite_float_or_default(value: Any, default: float = np.nan, clip_abs: float | None = 1e300) -> float:
    try:
        x = float(value)
    except Exception:
        return float(default)
    if not np.isfinite(x):
        return float(default)
    if clip_abs is not None and abs(x) > float(clip_abs):
        return float(np.sign(x) * float(clip_abs))
    return x


def _safe_ratio(num: float, den: float, *, default: float = 0.0, clip_abs: float = 1e300) -> float:
    try:
        num_f = float(num)
        den_f = float(den)
    except Exception:
        return float(default)
    if not np.isfinite(num_f) or not np.isfinite(den_f):
        return float(default)
    if abs(den_f) <= np.finfo(float).tiny:
        if abs(num_f) <= np.finfo(float).tiny:
            return float(default)
        return float(np.sign(num_f) * clip_abs)
    out = num_f / den_f
    if not np.isfinite(out):
        return float(np.sign(num_f) * clip_abs if num_f != 0 else default)
    if abs(out) > clip_abs:
        return float(np.sign(out) * clip_abs)
    return float(out)


def features_for_tp_model_and_json(features: dict[str, float] | None) -> dict[str, float]:
    """Shallow copy of summary features used for TP-model scoring and written to detection JSON."""
    if not isinstance(features, dict):
        return {}
    omit = _FEATURES_OMITTED_FROM_TP_MODEL_AND_JSON
    return {k: v for k, v in features.items() if k not in omit}


def _normalize_tp_bundle_after_load(bundle: dict[str, Any]) -> dict[str, Any]:
    """
    Return a shallow copy safe for scoring: never keep a bare ``GridSearchCV`` as ``estimator``
    (feature lab used to save the full search object; ``predict_proba`` should use ``best_estimator_``).
    """
    out = dict(bundle)
    est0 = out.get("estimator")
    if est0 is None:
        return out
    try:
        from sklearn.model_selection import GridSearchCV as _GSCV
    except ImportError:  # pragma: no cover
        return out
    if isinstance(est0, _GSCV):
        out["estimator"] = est0.best_estimator_
        _dvprint("[TP MODEL] bundle had GridSearchCV; using best_estimator_ for scoring")
    return out


def _resolve_tp_model_bundle_path(raw: str, detection_config_path: Path | None) -> Path:
    raw = (raw or "").strip()
    p = Path(raw).expanduser()
    if p.is_file():
        return p
    if detection_config_path is not None:
        cand = Path(detection_config_path).resolve().parent / raw
        if cand.is_file():
            return cand
    script_dir = Path(__file__).resolve().parent
    cand2 = script_dir / raw
    if cand2.is_file():
        return cand2
    return p


def _tp_model_prob_tp_from_features_path(
    features: dict[str, float] | None,
    bundle_path_raw: str,
    detection_config_path: Path | None,
) -> float | None:
    if joblib is None:
        print("[TP MODEL] joblib not installed; cannot score.")
        return None
    raw = str(bundle_path_raw or "").strip()
    if not raw:
        return None
    path = _resolve_tp_model_bundle_path(raw, detection_config_path)
    if not path.is_file():
        print(f"[TP MODEL] bundle not found: {path} (raw={raw!r})")
        return None
    key = str(path.resolve())
    try:
        global _tp_model_bundle_cache_by_path
        if key not in _tp_model_bundle_cache_by_path:
            _dvprint(f"[TP MODEL] loading bundle: {key}")
            raw_bundle = joblib.load(path)
            _tp_model_bundle_cache_by_path[key] = _normalize_tp_bundle_after_load(raw_bundle)
            est0 = _tp_model_bundle_cache_by_path[key]["estimator"]
            cls_est = getattr(est0, "best_estimator_", est0)
            if hasattr(cls_est, "classes_"):
                _dvprint(
                    f"[TP MODEL] model classes_={np.asarray(cls_est.classes_).tolist()} "
                    f"(P(TP) uses column for label 1)"
                )
        bundle = _tp_model_bundle_cache_by_path[key]
        est = bundle["estimator"]
        names = list(bundle["feature_names"])
        feat = features_for_tp_model_and_json(features)
        row = np.array([[_finite_float_or_default(feat.get(n, np.nan), default=np.nan) for n in names]], dtype=float)
        row[~np.isfinite(row)] = np.nan
        proba = est.predict_proba(row)[0]
        idx_override = bundle.get("tp_proba_column_index")
        if idx_override is not None:
            idx_tp = int(idx_override)
        else:
            cls_est = getattr(est, "best_estimator_", est)
            if hasattr(cls_est, "classes_"):
                cl = np.asarray(cls_est.classes_)
            else:
                clf = None
                if hasattr(cls_est, "named_steps"):
                    clf = cls_est.named_steps.get("clf")
                cl = np.asarray(getattr(clf, "classes_", [0, 1])) if clf is not None else np.array([0, 1])
            hits = np.where(cl == 1)[0]
            idx_tp = int(hits[0]) if hits.size else min(1, int(len(proba)) - 1)
        if idx_tp < 0 or idx_tp >= len(proba):
            raise IndexError(f"tp_proba_column_index={idx_tp} out of range for proba shape {proba.shape}")
        return float(proba[idx_tp])
    except Exception as exc:
        print(f"[TP MODEL] scoring failed: {exc}")
        import traceback

        traceback.print_exc()
        return None


def _tp_model_stage_config(detection_config: dict[str, Any], stage_idx: int) -> tuple[str, float]:
    """
    Return ``(bundle_path, threshold)`` for cascade stage index 1 or 2.

    Backward compatible:
    - stage 1 falls back to legacy ``tp_model_bundle_path``/``tp_model_path`` + ``tp_model_threshold``.
    - stage 2 has no legacy fallback and is optional (empty bundle path => disabled).
    """
    if int(stage_idx) == 1:
        raw = str(
            detection_config.get("tp_model_stage1_bundle_path")
            or detection_config.get("tp_model_stage1_path")
            or detection_config.get("tp_model_bundle_path")
            or detection_config.get("tp_model_path")
            or ""
        ).strip()
        thr = float(
            detection_config.get(
                "tp_model_stage1_threshold",
                detection_config.get("tp_model_threshold", 0.5),
            )
        )
        return raw, thr
    if int(stage_idx) == 2:
        raw = str(
            detection_config.get("tp_model_stage2_bundle_path")
            or detection_config.get("tp_model_stage2_path")
            or ""
        ).strip()
        thr = float(detection_config.get("tp_model_stage2_threshold", 0.5))
        return raw, thr
    raise ValueError(f"Unsupported TP-model stage index: {stage_idx}")


def tp_model_evaluate_summary(
    features: dict[str, float] | None,
    detection_config: dict[str, Any],
    detection_config_path: Path | None,
    context: str,
    *,
    accept_below_threshold: bool = False,
) -> tuple[bool, float | None, float | None, float | None]:
    """
    Return ``(ok, prob_tp_final, prob_tp_stage1, prob_tp_stage2)``.

    ``prob_tp_final`` matches legacy ``ProbTP`` (last evaluated stage score used for the gate).
    Stage-2 probability is only set when a stage-2 bundle is configured and scoring ran.
    """
    _tp_cascade_set_last(None)
    raw1, thr1 = _tp_model_stage_config(detection_config, 1)
    raw2, thr2 = _tp_model_stage_config(detection_config, 2)
    if not raw1:
        return True, None, None, None

    ml1 = _tp_model_prob_tp_from_features_path(features, raw1, detection_config_path)
    if ml1 is None:
        _tp_cascade_set_last(
            {
                "stage1_prob": "NA",
                "stage1_thr": f"{thr1:.6f}",
                "stage1_pass": "no",
                "stage2_eval": "no",
                "stage2_prob": "NA",
                "stage2_thr": f"{thr2:.6f}",
                "final_pass": "no",
            }
        )
        _dvprint(
            f"[TP MODEL] REJECT ({context}): could not obtain stage-1 P(TP) "
            f"(threshold={thr1:.6g}). Fix bundle path / joblib / feature bundle keys."
        )
        return False, None, None, None

    stage1_pass = bool(ml1 >= thr1)

    # Optional stage 2 gate; if configured, score it even when stage 1 fails so logs retain stage-2 score.
    if not raw2:
        final_pass = stage1_pass
        _tp_cascade_set_last(
            {
                "stage1_prob": f"{ml1:.6f}",
                "stage1_thr": f"{thr1:.6f}",
                "stage1_pass": "yes" if stage1_pass else "no",
                "stage2_eval": "no",
                "stage2_prob": "NA",
                "stage2_thr": f"{thr2:.6f}",
                "final_pass": "yes" if final_pass else "no",
            }
        )
        if final_pass:
            _dvprint(f"[TP MODEL] ACCEPT ({context}): P1(TP)={ml1:.6f} >= stage1_threshold={thr1:.6f}")
            return True, ml1, ml1, None
        if accept_below_threshold:
            _dvprint(
                f"[TP MODEL] ACCEPT DESPITE STAGE-1 THRESHOLD ({context}): "
                f"P1(TP)={ml1:.6f} < stage1_threshold={thr1:.6f} "
                f"(emit-summary-json-despite-tp-threshold)"
            )
            return True, ml1, ml1, None
        _dvprint(f"[TP MODEL] REJECT ({context}): P1(TP)={ml1:.6f} < stage1_threshold={thr1:.6f}")
        return False, ml1, ml1, None

    ml2 = _tp_model_prob_tp_from_features_path(features, raw2, detection_config_path)
    if ml2 is None:
        _tp_cascade_set_last(
            {
                "stage1_prob": f"{ml1:.6f}",
                "stage1_thr": f"{thr1:.6f}",
                "stage1_pass": "yes" if stage1_pass else "no",
                "stage2_eval": "yes",
                "stage2_prob": "NA",
                "stage2_thr": f"{thr2:.6f}",
                "final_pass": "no",
            }
        )
        _dvprint(
            f"[TP MODEL] REJECT ({context}): could not obtain stage-2 P(TP) "
            f"(threshold={thr2:.6g}; stage1_pass={'yes' if stage1_pass else 'no'})."
        )
        return False, ml1, ml1, None

    stage2_pass = bool(ml2 >= thr2)
    final_pass = bool(stage1_pass and stage2_pass)
    _tp_cascade_set_last(
        {
            "stage1_prob": f"{ml1:.6f}",
            "stage1_thr": f"{thr1:.6f}",
            "stage1_pass": "yes" if stage1_pass else "no",
            "stage2_eval": "yes",
            "stage2_prob": f"{ml2:.6f}",
            "stage2_thr": f"{thr2:.6f}",
            "final_pass": "yes" if final_pass else "no",
        }
    )

    if final_pass:
        _dvprint(
            f"[TP MODEL] ACCEPT ({context}): "
            f"P1(TP)={ml1:.6f} >= stage1_threshold={thr1:.6f}, "
            f"P2(TP)={ml2:.6f} >= stage2_threshold={thr2:.6f}"
        )
        return True, ml2, ml1, ml2

    if accept_below_threshold:
        _dvprint(
            f"[TP MODEL] ACCEPT DESPITE CASCADE THRESHOLD ({context}): "
            f"P1(TP)={ml1:.6f} (thr={thr1:.6f}), P2(TP)={ml2:.6f} (thr={thr2:.6f}) "
            f"(emit-summary-json-despite-tp-threshold)"
        )
        return True, ml2, ml1, ml2

    if not stage1_pass:
        _dvprint(
            f"[TP MODEL] REJECT ({context}): P1(TP)={ml1:.6f} < stage1_threshold={thr1:.6f} "
            f"(stage2 still scored: P2(TP)={ml2:.6f}, thr={thr2:.6f})"
        )
    else:
        _dvprint(f"[TP MODEL] REJECT ({context}): P2(TP)={ml2:.6f} < stage2_threshold={thr2:.6f}")
    return False, ml2, ml1, ml2


def _tp_cascade_thresholds_text(detection_config: dict[str, Any]) -> str:
    """Human-readable TP gate thresholds from detection config."""
    raw1, thr1 = _tp_model_stage_config(detection_config, 1)
    raw2, thr2 = _tp_model_stage_config(detection_config, 2)
    if not raw1:
        return "tp_gate=disabled"
    if not raw2:
        return f"tp_gate=stage1_only stage1_thr={thr1:.6f}"
    return f"tp_gate=cascade stage1_thr={thr1:.6f} stage2_thr={thr2:.6f}"


def _parse_last_tp_cascade_fields(text: str) -> dict[str, str] | None:
    lines = [ln.strip() for ln in str(text or "").splitlines() if "[TP CASCADE]" in ln]
    if not lines:
        return None
    out: dict[str, str] = {}
    for tok in lines[-1].split():
        if "=" not in tok:
            continue
        k, v = tok.split("=", 1)
        if k in {
            "stage1_prob",
            "stage1_thr",
            "stage1_pass",
            "stage2_eval",
            "stage2_prob",
            "stage2_thr",
            "final_pass",
        }:
            out[k] = v
    return out or None


def _tp_eval_reason_from_text(text: str) -> str:
    s = str(text or "")
    if "[TP MODEL] bundle not found:" in s:
        return "bundle_not_found"
    if "[TP MODEL] joblib not installed; cannot score." in s:
        return "joblib_missing"
    if "[TP MODEL] scoring failed:" in s:
        return "scoring_failed"
    if "[TP CASCADE]" in s:
        return "evaluated"
    return "not_evaluated"


def compute_summary_features_from_arrays(
    display_sxx_db: np.ndarray | None,
    times: np.ndarray | None,
    freqs: np.ndarray | None,
    min_col: int,
    max_col: int,
    min_row: int,
    max_row: int,
    chunk_detections: list[Any] | None,
    real_signal_chunk: np.ndarray | None = None,
    sample_rate: float | None = None,
    start_seconds: float | None = None,
    end_seconds: float | None = None,
    feature_fmin_hz: Any = None,
    feature_fmax_hz: Any = None,
    corr_full_matrix: np.ndarray | None = None,
    corr_full_times: np.ndarray | None = None,
    corr_full_freqs: np.ndarray | None = None,
) -> dict[str, float]:
    """Port of ganon10.SpectrogramViewer._compute_summary_features_from_arrays (unwhitened STFT dB grid)."""
    if display_sxx_db is None or times is None or freqs is None:
        return {}

    times = np.asarray(times)
    freqs = np.asarray(freqs)
    sxx = np.asarray(display_sxx_db)

    n_freqs, n_times = int(freqs.shape[0]), int(times.shape[0])
    if sxx.ndim != 2 or sxx.shape[0] != n_freqs or sxx.shape[1] != n_times:
        return {}

    min_col = int(max(0, min(min_col, n_times - 1)))
    max_col = int(max(0, min(max_col, n_times - 1)))
    min_row = int(max(0, min(min_row, n_freqs - 1)))
    max_row = int(max(0, min(max_row, n_freqs - 1)))

    freq_axis = freqs.astype(np.float64, copy=False)
    if feature_fmin_hz is not None:
        try:
            lo = int(np.searchsorted(freq_axis, float(feature_fmin_hz), side="left"))
            min_row = max(min_row, lo)
        except (TypeError, ValueError):
            pass
    if feature_fmax_hz is not None:
        try:
            hi = int(np.searchsorted(freq_axis, float(feature_fmax_hz), side="right")) - 1
            max_row = min(max_row, hi)
        except (TypeError, ValueError):
            pass

    if max_col < min_col or max_row < min_row:
        return {}

    spec_patch_db = sxx[min_row : max_row + 1, min_col : max_col + 1]
    if spec_patch_db.size == 0:
        return {}

    spec_patch = np.power(10.0, spec_patch_db.astype(np.float64, copy=False) / 10.0)
    spec_patch = np.maximum(spec_patch, np.finfo(float).tiny)

    freqs_patch = freqs[min_row : max_row + 1].astype(np.float64, copy=False)
    times_patch = times[min_col : max_col + 1].astype(np.float64, copy=False)

    spectral_profile = np.sum(spec_patch, axis=1)
    temporal_profile = np.sum(spec_patch, axis=0)

    profile_grid_hz = np.linspace(0.0, 1000.0, 128, dtype=np.float64)
    profile_min_hz = float(profile_grid_hz[0])
    profile_max_hz = float(profile_grid_hz[-1])
    profile_row_lo = int(np.searchsorted(freq_axis, profile_min_hz, side='left'))
    profile_row_hi = int(np.searchsorted(freq_axis, profile_max_hz, side='right')) - 1
    profile_row_lo = max(0, min(profile_row_lo, n_freqs - 1))
    profile_row_hi = max(0, min(profile_row_hi, n_freqs - 1))
    if profile_row_hi < profile_row_lo:
        return {}
    profile_freqs = freqs[profile_row_lo : profile_row_hi + 1].astype(np.float64, copy=False)
    profile_spec_patch_db = sxx[profile_row_lo : profile_row_hi + 1, min_col : max_col + 1]
    if profile_spec_patch_db.size == 0:
        return {}

    def _resample_profile_to_grid(src_freqs, src_values, target_freqs):
        src_freqs = np.asarray(src_freqs, dtype=np.float64)
        src_values = np.asarray(src_values, dtype=np.float64)
        target_freqs = np.asarray(target_freqs, dtype=np.float64)
        finite = np.isfinite(src_freqs) & np.isfinite(src_values)
        if np.count_nonzero(finite) < 2:
            return np.full(target_freqs.shape, np.nan, dtype=np.float64)
        src_freqs = src_freqs[finite]
        src_values = src_values[finite]
        order = np.argsort(src_freqs)
        src_freqs = src_freqs[order]
        src_values = src_values[order]
        uniq_freqs, uniq_idx = np.unique(src_freqs, return_index=True)
        src_freqs = uniq_freqs
        src_values = src_values[uniq_idx]
        if src_freqs.size < 2:
            return np.full(target_freqs.shape, np.nan, dtype=np.float64)
        out = np.full(target_freqs.shape, np.nan, dtype=np.float64)
        valid_target = (target_freqs >= src_freqs[0]) & (target_freqs <= src_freqs[-1])
        if np.any(valid_target):
            out[valid_target] = np.interp(target_freqs[valid_target], src_freqs, src_values)
        return out

    corr_max_profile_resampled = np.full(profile_grid_hz.shape, np.nan, dtype=np.float64)
    corr_center_profile_resampled = np.full(profile_grid_hz.shape, np.nan, dtype=np.float64)
    corr_mean_profile_resampled = np.full(profile_grid_hz.shape, np.nan, dtype=np.float64)
    if corr_full_matrix is not None and corr_full_times is not None and corr_full_freqs is not None:
        corr_m = np.asarray(corr_full_matrix, dtype=np.float64)
        corr_t = np.asarray(corr_full_times, dtype=np.float64)
        corr_f = np.asarray(corr_full_freqs, dtype=np.float64)
        if corr_m.ndim == 2 and corr_t.size and corr_f.size:
            corr_col_mask = (corr_t >= float(times[min_col])) & (corr_t <= float(times[max_col]))
            corr_row_mask = (corr_f >= profile_min_hz) & (corr_f <= profile_max_hz)
            if np.any(corr_col_mask) and np.any(corr_row_mask):
                corr_sub = corr_m[np.ix_(corr_row_mask, corr_col_mask)]
                if corr_sub.size > 0:
                    corr_center_col_idx = int(np.clip(np.round(0.5 * (np.where(corr_col_mask)[0][0] + np.where(corr_col_mask)[0][-1])), 0, corr_m.shape[1] - 1))
                    with np.errstate(all='ignore'):
                        corr_max_profile = np.nanmax(corr_sub, axis=1)
                        corr_mean_profile = np.nanmean(corr_sub, axis=1)
                        corr_center_profile = corr_m[corr_row_mask, corr_center_col_idx]
                    corr_freqs_sel = corr_f[corr_row_mask]
                    corr_max_profile_resampled = _resample_profile_to_grid(corr_freqs_sel, corr_max_profile, profile_grid_hz)
                    corr_center_profile_resampled = _resample_profile_to_grid(corr_freqs_sel, corr_center_profile, profile_grid_hz)
                    corr_mean_profile_resampled = _resample_profile_to_grid(corr_freqs_sel, corr_mean_profile, profile_grid_hz)
    amp_max_profile = np.nanmax(profile_spec_patch_db, axis=1)
    amp_mean_profile = np.nanmean(profile_spec_patch_db, axis=1)
    amp_center_col_idx_local = int(np.clip(round(0.5 * (profile_spec_patch_db.shape[1] - 1)), 0, profile_spec_patch_db.shape[1] - 1))
    amp_center_profile = profile_spec_patch_db[:, amp_center_col_idx_local]
    amp_max_profile_resampled = _resample_profile_to_grid(profile_freqs, amp_max_profile, profile_grid_hz)
    amp_center_profile_resampled = _resample_profile_to_grid(profile_freqs, amp_center_profile, profile_grid_hz)
    amp_mean_profile_resampled = _resample_profile_to_grid(profile_freqs, amp_mean_profile, profile_grid_hz)

    total_spec = float(np.sum(spectral_profile))
    total_time = float(np.sum(temporal_profile))
    if total_spec <= 0.0 or total_time <= 0.0:
        return {}

    def _outer_span_hz_or_s(axis: np.ndarray) -> float:
        n = axis.size
        if n <= 1:
            return 0.0
        d = float(np.median(np.diff(axis)))
        if not np.isfinite(d) or d <= 0.0:
            d = float(axis[-1] - axis[0])
        return float(max(0.0, axis[-1] - axis[0] + d))

    bandwidth_hz = _outer_span_hz_or_s(freqs_patch)
    time_span_s = max(1e-9, _outer_span_hz_or_s(times_patch))

    center_freq_hz = 0.5 * float(freqs_patch[0] + freqs_patch[-1])
    peak_idx = int(np.argmax(spectral_profile))
    peak_freq_hz = float(freqs_patch[peak_idx])

    spectral_centroid_hz = float(np.sum(freqs_patch * spectral_profile) / total_spec)
    spectral_spread_hz = float(
        np.sqrt(np.sum((freqs_patch - spectral_centroid_hz) ** 2 * spectral_profile) / total_spec)
    )

    cumulative = np.cumsum(spectral_profile)

    def _freq_at_energy_fraction(q: float) -> float:
        target = float(q) * total_spec
        idx = int(np.searchsorted(cumulative, target, side="left"))
        idx = max(0, min(idx, len(freqs_patch) - 1))
        if idx == 0:
            return float(freqs_patch[0])
        prev_c = float(cumulative[idx - 1])
        cur_c = float(cumulative[idx])
        f0, f1 = float(freqs_patch[idx - 1]), float(freqs_patch[idx])
        if cur_c <= prev_c:
            return float(f1)
        t = (target - prev_c) / (cur_c - prev_c)
        return float(f0 + t * (f1 - f0))

    spectral_rolloff_95_hz = _freq_at_energy_fraction(0.95)

    gm = float(np.exp(np.mean(np.log(spectral_profile + np.finfo(float).tiny))))
    am = float(np.mean(spectral_profile))
    spectral_flatness = gm / max(am, np.finfo(float).tiny)

    p = spectral_profile / total_spec
    spectral_entropy = float(-np.sum(p * np.log2(p + np.finfo(float).tiny)))

    if spectral_spread_hz > 0.0:
        norm_diff = (freqs_patch - spectral_centroid_hz) / spectral_spread_hz
        spectral_skewness = float(np.sum(norm_diff**3 * p))
        spectral_kurtosis = float(np.sum(norm_diff**4 * p))
    else:
        spectral_skewness = 0.0
        spectral_kurtosis = 0.0

    f_lo_90 = _freq_at_energy_fraction(0.05)
    f_hi_90 = _freq_at_energy_fraction(0.95)
    f_lo_50 = _freq_at_energy_fraction(0.25)
    f_hi_50 = _freq_at_energy_fraction(0.75)
    occupied_bandwidth_90_hz = float(max(0.0, f_hi_90 - f_lo_90))
    occupied_bandwidth_50_hz = float(max(0.0, f_hi_50 - f_lo_50))

    low_mask = freqs_patch < 1000.0
    mid_mask = (freqs_patch >= 1000.0) & (freqs_patch < 2500.0)
    high_mask = freqs_patch >= 2500.0

    low_freq_energy_ratio = (
        float(np.sum(spectral_profile[low_mask]) / total_spec) if np.any(low_mask) else 0.0
    )
    mid_freq_energy_ratio = (
        float(np.sum(spectral_profile[mid_mask]) / total_spec) if np.any(mid_mask) else 0.0
    )
    high_freq_energy_ratio = (
        float(np.sum(spectral_profile[high_mask]) / total_spec) if np.any(high_mask) else 0.0
    )

    # Sub-150 Hz: use the **full** frequency axis for the same time columns as the bbox patch.
    # Other features use ``freqs_patch`` (detection band only); HF-only boxes would otherwise
    # yield 0.0 here because no rows lie below 150 Hz in the patch.
    time_slice_db = sxx[:, min_col : max_col + 1]
    time_slice_lin = np.power(10.0, time_slice_db.astype(np.float64, copy=False) / 10.0)
    time_slice_lin = np.maximum(time_slice_lin, np.finfo(float).tiny)
    spectral_profile_full_f = np.sum(time_slice_lin, axis=1)
    total_spec_full_f = float(np.sum(spectral_profile_full_f))
    sub150_mask_full = freq_axis < 150.0
    supra150_mask_full = freq_axis >= 150.0
    e_sub150 = (
        float(np.sum(spectral_profile_full_f[sub150_mask_full])) if np.any(sub150_mask_full) else 0.0
    )
    e_supra150 = (
        float(np.sum(spectral_profile_full_f[supra150_mask_full])) if np.any(supra150_mask_full) else 0.0
    )
    sub150hz_spectral_energy_fraction = _safe_ratio(e_sub150, total_spec_full_f, default=0.0)
    sub150hz_vs_supra150hz_spectral_energy_ratio = _safe_ratio(e_sub150, e_supra150, default=0.0)

    # Same full-freq time slice: broadband LF vs narrow HF reference (rumble vs thing).
    lf_20_200_mask = (freq_axis >= 20.0) & (freq_axis <= 200.0)
    hf_3500_3800_mask = (freq_axis >= 3500.0) & (freq_axis <= 3800.0)
    e_lf_20_200 = (
        float(np.sum(spectral_profile_full_f[lf_20_200_mask])) if np.any(lf_20_200_mask) else 0.0
    )
    e_hf_3500_3800 = (
        float(np.sum(spectral_profile_full_f[hf_3500_3800_mask])) if np.any(hf_3500_3800_mask) else 0.0
    )
    spectral_energy_20_200_over_3500_3800_hz_ratio = _safe_ratio(e_lf_20_200, e_hf_3500_3800, default=0.0)
    spectral_energy_20_200_over_3500_3800_hz_log1p_ratio = float(
        np.log10(1.0 + max(0.0, spectral_energy_20_200_over_3500_3800_hz_ratio))
    )
    m_lf_20_200 = (
        float(np.mean(spectral_profile_full_f[lf_20_200_mask])) if np.any(lf_20_200_mask) else 0.0
    )
    m_hf_3500_3800 = (
        float(np.mean(spectral_profile_full_f[hf_3500_3800_mask])) if np.any(hf_3500_3800_mask) else 0.0
    )
    spectral_mean_energy_20_200_over_3500_3800_hz_ratio = _safe_ratio(
        m_lf_20_200, m_hf_3500_3800, default=0.0
    )

    spectral_peak = float(np.max(spectral_profile))
    spectral_mean = float(np.mean(spectral_profile))
    spectral_crest_factor = spectral_peak / max(spectral_mean, np.finfo(float).tiny)
    peak_to_centroid_ratio = peak_freq_hz / max(spectral_centroid_hz, 1e-12)
    peak_to_mean_spectral_power = spectral_peak / max(spectral_mean, np.finfo(float).tiny)

    dets = [] if chunk_detections is None else chunk_detections
    peak_values = np.array([float(det.peak_value) for det in dets], dtype=float)
    mean_correlation = float(np.mean(peak_values)) if peak_values.size else 0.0
    max_correlation = float(np.max(peak_values)) if peak_values.size else 0.0
    correlation_std = float(np.std(peak_values)) if peak_values.size > 1 else 0.0

    harmonic_comb_best_f0_hz = 0.0
    harmonic_comb_energy_ratio = 0.0
    f_max_patch = float(freqs_patch[-1])
    f_min_patch = float(freqs_patch[0])
    for f0_try in np.arange(60.0, 601.0, 4.0):
        harm_sum = 0.0
        k = 1
        while k <= 48:
            fh = f0_try * k
            if fh > f_max_patch + 1e-6:
                break
            if fh >= f_min_patch - 1e-6:
                idx = int(np.argmin(np.abs(freqs_patch - fh)))
                harm_sum += float(spectral_profile[idx])
            k += 1
        ratio_try = harm_sum / total_spec if total_spec > 0 else 0.0
        if ratio_try > harmonic_comb_energy_ratio:
            harmonic_comb_energy_ratio = ratio_try
            harmonic_comb_best_f0_hz = float(f0_try)

    log_spec = np.log(spec_patch + np.finfo(float).tiny)
    if log_spec.shape[1] > 1:
        spectral_flux_mean = float(np.mean(np.abs(np.diff(log_spec, axis=1))))
    else:
        spectral_flux_mean = 0.0

    tp_norm = temporal_profile / np.sum(temporal_profile)
    temporal_energy_centroid_s = float(np.sum(tp_norm * times_patch))
    tr = (times_patch - float(times_patch[0])) / max(time_span_s, 1e-12)
    temporal_energy_centroid_norm = float(np.sum(tp_norm * tr))

    n_cols = int(spec_patch.shape[1])
    if n_cols > 1:
        col_sums = np.sum(spec_patch, axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            col_centroids = np.sum(freqs_patch[:, np.newaxis] * spec_patch, axis=0) / np.maximum(
                col_sums, np.finfo(float).tiny
            )
        col_centroids = np.where(np.isfinite(col_centroids), col_centroids, 0.0)
        peak_rows = np.argmax(spec_patch, axis=0)
        peak_freq_cols = np.asarray(freqs_patch[peak_rows], dtype=np.float64)
        t_rel = times_patch.astype(np.float64) - float(np.mean(times_patch))
        tt = float(np.dot(t_rel, t_rel))
        if tt > 1e-24:
            spectral_centroid_drift_hz_per_s = float(np.dot(t_rel, col_centroids) / tt)
            peak_freq_drift_hz_per_s = float(np.dot(t_rel, peak_freq_cols) / tt)
        else:
            spectral_centroid_drift_hz_per_s = 0.0
            peak_freq_drift_hz_per_s = 0.0
    else:
        spectral_centroid_drift_hz_per_s = 0.0
        peak_freq_drift_hz_per_s = 0.0

    def _hz_to_mel(f: Any) -> Any:
        return 2595.0 * np.log10(1.0 + np.asarray(f) / 700.0)

    def _mel_to_hz(m: Any) -> Any:
        return 700.0 * (10.0 ** (np.asarray(m) / 2595.0) - 1.0)

    mel_lo_hz = max(400.0, f_min_patch)
    mel_hi_hz = min(3000.0, f_max_patch)
    mel_band_energies = [0.0] * 16
    if mel_hi_hz > mel_lo_hz + 1.0:
        m0 = _hz_to_mel(mel_lo_hz)
        m1 = _hz_to_mel(mel_hi_hz)
        mel_edges = np.linspace(m0, m1, 17)
        hz_edges = _mel_to_hz(mel_edges)
        for mb in range(16):
            lo_e, hi_e = float(hz_edges[mb]), float(hz_edges[mb + 1])
            if mb < 15:
                band_m = (freqs_patch >= lo_e) & (freqs_patch < hi_e)
            else:
                band_m = (freqs_patch >= lo_e) & (freqs_patch <= hi_e)
            mel_band_energies[mb] = (
                float(np.sum(spectral_profile[band_m]) / total_spec) if np.any(band_m) else 0.0
            )

    env_mod_peak_hz = 0.0
    env_mod_peak_prominence = 0.0
    env_mod_depth = 0.0
    env_mod_spectral_flatness = 0.0

    signal_mean = 0.0
    signal_std = 0.0
    signal_rms = 0.0
    signal_peak_abs = 0.0
    signal_skewness = 0.0
    signal_kurtosis = 0.0
    zero_crossing_rate = 0.0
    mean_abs_amplitude = 0.0
    crest_factor = 0.0
    waveform_entropy = 0.0
    impulse_factor = 0.0
    shape_factor = 0.0
    clearance_factor = 0.0
    full_segment_mean_amplitude_50_300hz = 0.0
    full_segment_average_amplitude_50_300hz = 0.0
    full_segment_sum_amplitude_50_300hz = 0.0

    if (
        real_signal_chunk is not None
        and sample_rate is not None
        and float(sample_rate) > 0.0
        and start_seconds is not None
        and end_seconds is not None
    ):
        fs = float(sample_rate)
        start_sample = int(round(float(start_seconds) * fs))
        end_sample = int(round(float(end_seconds) * fs))

        rsc = np.asarray(real_signal_chunk)
        if rsc.size > 0:
            x_full = rsc.astype(np.float64, copy=False)
            x_full = x_full - float(np.mean(x_full))
            amp_spec = np.abs(np.fft.rfft(x_full))
            f_amp = np.fft.rfftfreq(x_full.size, d=1.0 / fs)
            band_50_300 = (f_amp >= 50.0) & (f_amp <= 300.0)
            if np.any(band_50_300):
                band_vals = amp_spec[band_50_300]
                full_segment_mean_amplitude_50_300hz = float(np.mean(band_vals))
                full_segment_average_amplitude_50_300hz = float(np.mean(band_vals))
                full_segment_sum_amplitude_50_300hz = float(np.sum(band_vals))
        start_sample = max(0, min(start_sample, rsc.size))
        end_sample = max(0, min(end_sample, rsc.size))

        if end_sample > start_sample:
            x = rsc[start_sample:end_sample].astype(np.float64, copy=False)
            n = int(x.size)
            if n > 0:
                signal_mean = float(np.mean(x))
                signal_std = float(np.std(x, ddof=0))
                signal_rms = float(np.sqrt(np.mean(x * x)))
                signal_peak_abs = float(np.max(np.abs(x)))
                mean_abs_amplitude = float(np.mean(np.abs(x)))

                std_sample = float(np.std(x, ddof=1)) if n > 1 else 0.0
                if std_sample > 0.0:
                    z = (x - signal_mean) / std_sample
                    signal_skewness = float(np.mean(z * z * z))
                    signal_kurtosis = float(np.mean(z * z * z * z) - 3.0)

                if n > 1:
                    crossings = int(np.sum(x[:-1] * x[1:] < 0))
                    duration_s = float(n - 1) / fs
                    zero_crossing_rate = float(crossings / max(duration_s, 1e-12))

                crest_factor = signal_peak_abs / max(signal_rms, 1e-12)
                impulse_factor = signal_peak_abs / max(mean_abs_amplitude, 1e-12)
                shape_factor = signal_rms / max(mean_abs_amplitude, 1e-12)

                sqrt_abs_mean = float(np.mean(np.sqrt(np.abs(x))))
                clearance_factor = signal_peak_abs / max(sqrt_abs_mean * sqrt_abs_mean, 1e-12)

                abs_x = np.abs(x)
                abs_sum = float(np.sum(abs_x))
                if abs_sum > 0.0:
                    px = abs_x / abs_sum
                    waveform_entropy = float(-np.sum(px * np.log2(px + np.finfo(float).tiny)))

                bp_lo = float(feature_fmin_hz) if feature_fmin_hz is not None else 400.0
                bp_hi = float(feature_fmax_hz) if feature_fmax_hz is not None else 3000.0
                bp_lo = max(40.0, min(bp_lo, fs * 0.5 - 20.0))
                bp_hi = min(fs * 0.5 - 1.0, max(bp_hi, bp_lo + 10.0))
                if n >= 64 and bp_hi > bp_lo:
                    nyq = fs * 0.5
                    try:
                        b_bp, a_bp = butter(4, [bp_lo / nyq, bp_hi / nyq], btype="band")
                        x_f = filtfilt(b_bp, a_bp, x)
                        env = np.abs(hilbert(x_f))
                        env = env - float(np.mean(env))
                        spec_e = np.abs(np.fft.rfft(env)) ** 2
                        fe = np.fft.rfftfreq(env.size, d=1.0 / fs)
                        mod_mask = (fe >= 5.0) & (fe <= 500.0)
                        if np.any(mod_mask):
                            sub = spec_e[mod_mask]
                            fe_sub = fe[mod_mask]
                            k_peak = int(np.argmax(sub))
                            env_mod_peak_hz = float(fe_sub[k_peak])
                            ssum = float(np.sum(sub))
                            env_mod_peak_prominence = float(sub[k_peak] / max(ssum, np.finfo(float).tiny))
                            gm_e = float(np.exp(np.mean(np.log(sub + np.finfo(float).tiny))))
                            am_e = float(np.mean(sub))
                            env_mod_spectral_flatness = float(gm_e / max(am_e, np.finfo(float).tiny))
                        env_mod_depth = float(
                            (float(np.max(env)) - float(np.min(env)))
                            / max(float(np.mean(np.abs(x_f))), 1e-12)
                        )
                    except ValueError:
                        pass

    feat_out: dict[str, float] = {
        "bandwidth_hz": float(bandwidth_hz),
        "center_freq_hz": float(center_freq_hz),
        "peak_freq_hz": float(peak_freq_hz),
        "spectral_centroid_hz": float(spectral_centroid_hz),
        "spectral_spread_hz": float(spectral_spread_hz),
        "spectral_rolloff_95_hz": float(spectral_rolloff_95_hz),
        "spectral_flatness": float(spectral_flatness),
        "spectral_entropy": float(spectral_entropy),
        "spectral_skewness": float(spectral_skewness),
        "spectral_kurtosis": float(spectral_kurtosis),
        "occupied_bandwidth_90_hz": float(occupied_bandwidth_90_hz),
        "occupied_bandwidth_50_hz": float(occupied_bandwidth_50_hz),
        "low_freq_energy_ratio": float(low_freq_energy_ratio),
        "mid_freq_energy_ratio": float(mid_freq_energy_ratio),
        "high_freq_energy_ratio": float(high_freq_energy_ratio),
        "sub150hz_spectral_energy_fraction": float(sub150hz_spectral_energy_fraction),
        "sub150hz_vs_supra150hz_spectral_energy_ratio": float(sub150hz_vs_supra150hz_spectral_energy_ratio),
        "spectral_energy_20_200_over_3500_3800_hz_ratio": float(spectral_energy_20_200_over_3500_3800_hz_ratio),
        "spectral_energy_20_200_over_3500_3800_hz_log1p_ratio": float(
            spectral_energy_20_200_over_3500_3800_hz_log1p_ratio
        ),
        "spectral_mean_energy_20_200_over_3500_3800_hz_ratio": float(
            spectral_mean_energy_20_200_over_3500_3800_hz_ratio
        ),
        "spectral_crest_factor": float(spectral_crest_factor),
        "peak_to_centroid_ratio": float(peak_to_centroid_ratio),
        "peak_to_mean_spectral_power": float(peak_to_mean_spectral_power),
        "mean_correlation": float(mean_correlation),
        "max_correlation": float(max_correlation),
        "correlation_std": float(correlation_std),
        "harmonic_comb_best_f0_hz": float(harmonic_comb_best_f0_hz),
        "harmonic_comb_energy_ratio": float(harmonic_comb_energy_ratio),
        "spectral_flux_mean": float(spectral_flux_mean),
        "temporal_energy_centroid_s": float(temporal_energy_centroid_s),
        "temporal_energy_centroid_norm": float(temporal_energy_centroid_norm),
        "spectral_centroid_drift_hz_per_s": float(spectral_centroid_drift_hz_per_s),
        "peak_freq_drift_hz_per_s": float(peak_freq_drift_hz_per_s),
        "env_mod_peak_hz": float(env_mod_peak_hz),
        "env_mod_peak_prominence": float(env_mod_peak_prominence),
        "env_mod_depth": float(env_mod_depth),
        "env_mod_spectral_flatness": float(env_mod_spectral_flatness),
        "aspect_ratio": float(bandwidth_hz / time_span_s),
        "signal_mean": float(signal_mean),
        "signal_std": float(signal_std),
        "signal_rms": float(signal_rms),
        "signal_peak_abs": float(signal_peak_abs),
        "signal_skewness": float(signal_skewness),
        "signal_kurtosis": float(signal_kurtosis),
        "zero_crossing_rate": float(zero_crossing_rate),
        "mean_abs_amplitude": float(mean_abs_amplitude),
        "crest_factor": float(crest_factor),
        "waveform_entropy": float(waveform_entropy),
        "impulse_factor": float(impulse_factor),
        "shape_factor": float(shape_factor),
        "clearance_factor": float(clearance_factor),
        "full_segment_mean_amplitude_50_300hz": float(full_segment_mean_amplitude_50_300hz),
        "full_segment_average_amplitude_50_300hz": float(full_segment_average_amplitude_50_300hz),
        "full_segment_sum_amplitude_50_300hz": float(full_segment_sum_amplitude_50_300hz),
    }
    for i, v in enumerate(mel_band_energies):
        feat_out[f"mel_band_energy_{i + 1:02d}"] = float(v)
    feat_out['ProfileFeatures_0_1000_128'] = {
        'profile_grid_hz': profile_grid_hz.tolist(),
        'corr_max_profile': corr_max_profile_resampled.tolist(),
        'corr_center_profile': corr_center_profile_resampled.tolist(),
        'corr_mean_profile': corr_mean_profile_resampled.tolist(),
        'amp_max_profile': amp_max_profile_resampled.tolist(),
        'amp_center_profile': amp_center_profile_resampled.tolist(),
        'amp_mean_profile': amp_mean_profile_resampled.tolist(),
        'debug': {
            'grid_bins': int(profile_grid_hz.size),
            'grid_min_hz': float(profile_grid_hz[0]),
            'grid_max_hz': float(profile_grid_hz[-1]),
            'corr_any_finite': bool(np.isfinite(corr_max_profile_resampled).any() or np.isfinite(corr_center_profile_resampled).any() or np.isfinite(corr_mean_profile_resampled).any()),
            'amp_any_finite': bool(np.isfinite(amp_max_profile_resampled).any() or np.isfinite(amp_center_profile_resampled).any() or np.isfinite(amp_mean_profile_resampled).any()),
        },
    }
    return feat_out


def _filter_verbose(verbose: bool) -> bool:
    return bool(verbose or _detection_verbose_logs())


def choose_workers(requested: int) -> int:
    cpu = os.cpu_count() or 1
    if requested and requested > 0:
        return max(1, requested)
    return min(8, max(1, cpu))


def detection_time_and_freq_bounds(det: Any, times: np.ndarray, freqs: np.ndarray) -> tuple[float, float, float, float]:
    c0, c1 = det.bbox_cols
    r0, r1 = det.bbox_rows
    c0 = max(0, min(c0, len(times) - 1))
    c1 = max(0, min(c1, len(times) - 1))
    r0 = max(0, min(r0, len(freqs) - 1))
    r1 = max(0, min(r1, len(freqs) - 1))
    return float(times[c0]), float(times[c1]), float(freqs[r0]), float(freqs[r1])


def _filter_detections_duration_bandwidth_gap_core(
    detections: list[Any] | None,
    times: np.ndarray,
    freqs: np.ndarray,
    signal: np.ndarray,
    sample_rate: float,
    detection_config: dict[str, Any],
    *,
    skip_gap_fraction_check: bool = False,
    verbose: bool = False,
) -> list[Any]:
    if not detections:
        return []
    min_duration = float(detection_config.get("min_duration", 0.0))
    max_duration = float(detection_config.get("max_duration", 1e6))
    min_bandwidth = float(detection_config.get("min_bandwidth", 0.0))
    max_bandwidth = float(detection_config.get("max_bandwidth", 1e6))
    individual_min_freq = float(detection_config.get("individual_box_min_hz", 0.0) or 0.0)
    individual_max_freq = float(detection_config.get("individual_box_max_hz", 0.0) or 0.0)
    reject_gaps = bool(detection_config.get("reject_gaps", False))
    lt = np.asarray(times, dtype=float)
    lf = np.asarray(freqs, dtype=float)
    sig = np.asarray(signal)
    loud = _filter_verbose(verbose)
    passed: list[Any] = []
    for i, det in enumerate(detections):
        t0, t1, f0, f1 = detection_time_and_freq_bounds(det, lt, lf)
        duration = abs(t1 - t0)
        bandwidth = abs(f1 - f0)
        min_freq = min(f0, f1)
        max_freq = max(f0, f1)
        if loud:
            print(
                f"[FILTER] det[{i}] peak={float(det.peak_value):.4f} "
                f"t={t0:.3f}-{t1:.3f}s duration={duration:.3f}s "
                f"f={f0:.1f}-{f1:.1f}Hz bandwidth={bandwidth:.1f}Hz"
            )
        if individual_min_freq > 0.0 and min_freq < individual_min_freq:
            if loud:
                print("[FILTER]  -> REJECTED by individual min-freq floor")
            continue
        if individual_max_freq > 0.0 and max_freq > individual_max_freq:
            if loud:
                print("[FILTER]  -> REJECTED by individual max-freq ceiling")
            continue
        if duration < min_duration or duration > max_duration:
            if loud:
                print("[FILTER]  -> REJECTED by duration")
            continue
        if bandwidth < min_bandwidth or bandwidth > max_bandwidth:
            if loud:
                print("[FILTER]  -> REJECTED by bandwidth")
            continue
        if reject_gaps and not skip_gap_fraction_check and sig.size and sample_rate > 0:
            start_sample = int(t0 * sample_rate)
            end_sample = int(t1 * sample_rate)
            start_sample = max(0, min(start_sample, len(sig) - 1))
            end_sample = max(0, min(end_sample, len(sig)))
            if end_sample > start_sample:
                seg = sig[start_sample:end_sample]
                zero_percent = 100.0 * int(np.sum(seg == 0.0)) / len(seg)
                if loud:
                    print(f"[FILTER]  zero_percent={zero_percent:.1f}%")
                if zero_percent > 90.0:
                    if loud:
                        print("[FILTER]  -> REJECTED by gap detection")
                    continue
        passed.append(det)
    return passed


def filter_detections_for_chunk(
    detections: list[Any],
    times: np.ndarray,
    freqs: np.ndarray,
    corr_matrix: np.ndarray | None,
    signal: np.ndarray,
    sample_rate: float,
    detection_config: dict[str, Any],
    harmonic_spec: HarmonicSpec | None,
    verbose: bool = False,
    *,
    skip_gap_fraction_check: bool = False,
) -> list[Any]:
    count_multiple_same_band = bool(detection_config.get("count_multiple_detections_same_band", False))
    harmonic_requirement = int(detection_config.get("harmonic_requirement", 1))
    loud = _filter_verbose(verbose)

    passed = _filter_detections_duration_bandwidth_gap_core(
        detections,
        times,
        freqs,
        signal,
        sample_rate,
        detection_config,
        skip_gap_fraction_check=skip_gap_fraction_check,
        verbose=verbose,
    )

    if harmonic_spec is None:
        return passed

    matched_detections: list[Any] = []
    matched_band_indices: list[int] = []
    for i, det in enumerate(passed):
        freq = float(freqs[det.peak_row]) if det.peak_row < len(freqs) else 0.0
        matched_band = None
        for band_idx, r in enumerate(harmonic_spec.ranges):
            if r[0] <= freq <= r[1]:
                matched_band = band_idx
                matched_detections.append(det)
                matched_band_indices.append(band_idx)
                break
        if loud:
            print(
                f"[HARMONIC] det[{i}] peak_col={det.peak_col} peak_row={det.peak_row} "
                f"freq={freq:.3f}Hz peak_value={float(det.peak_value):.4f} matched_band={matched_band}"
            )

    if count_multiple_same_band:
        count_in_range = len(matched_detections)
        if loud:
            print(f"[HARMONIC] matched detections in chunk: {count_in_range}")
        return matched_detections if count_in_range >= harmonic_requirement else []

    bands_present = set(matched_band_indices)
    count_in_range = len(bands_present)
    if loud:
        print(f"[HARMONIC] bands present in chunk: {sorted(list(bands_present))}")
        print(f"[HARMONIC] unique bands matched in chunk: {count_in_range}")
    return matched_detections if count_in_range >= harmonic_requirement else []


def summary_candidate_passes_filters(
    min_freq: float,
    detection_config: dict[str, Any],
    verbose: bool = False,
    chunk_idx: int | None = None,
    max_freq: float | None = None,
    stats: SummaryRejectionStats | None = None,
) -> bool:
    """Check if a summary candidate passes all configured filters."""
    if stats:
        stats.record_attempt()

    summary_low_freq_max = float(detection_config.get("summary_low_freq_max_hz", 0.0))
    if summary_low_freq_max > 0.0 and min_freq > summary_low_freq_max:
        if stats:
            stats.record_min_freq_reject(min_freq, summary_low_freq_max)
        if _filter_verbose(verbose):
            where = f" chunk={chunk_idx}" if chunk_idx is not None else ""
            print(
                f"[SUMMARY BOX REJECT]{where} summary min freq {min_freq:.1f} Hz > "
                f"allowed {summary_low_freq_max:.1f} Hz"
            )
        return False

    summary_box_min = float(detection_config.get("summary_box_min_hz", 0.0))
    if summary_box_min > 0.0 and min_freq < summary_box_min:
        if stats:
            stats.record_summary_box_min_freq_reject(min_freq, summary_box_min)
        if _filter_verbose(verbose):
            where = f" chunk={chunk_idx}" if chunk_idx is not None else ""
            print(
                f"[SUMMARY BOX REJECT]{where} summary min freq {min_freq:.1f} Hz < "
                f"required minimum {summary_box_min:.1f} Hz"
            )
        return False

    summary_box_max = float(detection_config.get("summary_box_max_hz", 0.0))
    if summary_box_max > 0.0 and max_freq is not None and max_freq > summary_box_max:
        if stats:
            stats.record_summary_box_max_freq_reject(max_freq, summary_box_max)
        if _filter_verbose(verbose):
            where = f" chunk={chunk_idx}" if chunk_idx is not None else ""
            print(
                f"[SUMMARY BOX REJECT]{where} summary max freq {max_freq:.1f} Hz > "
                f"allowed maximum {summary_box_max:.1f} Hz"
            )
        return False

    # Check summary bandwidth if max_freq is provided
    if max_freq is not None:
        bandwidth_hz = abs(max_freq - min_freq)
        summary_min_bandwidth = float(detection_config.get("summary_min_bandwidth_hz", 0.0))
        summary_max_bandwidth = float(detection_config.get("summary_max_bandwidth_hz", 1e6))

        if summary_min_bandwidth > 0.0 and bandwidth_hz < summary_min_bandwidth:
            if stats:
                stats.record_min_bandwidth_reject(bandwidth_hz, summary_min_bandwidth)
            if _filter_verbose(verbose):
                where = f" chunk={chunk_idx}" if chunk_idx is not None else ""
                print(
                    f"[SUMMARY BOX REJECT]{where} summary bandwidth {bandwidth_hz:.1f} Hz < "
                    f"min allowed {summary_min_bandwidth:.1f} Hz"
                )
            return False

        if summary_max_bandwidth < 1e6 and bandwidth_hz > summary_max_bandwidth:
            if stats:
                stats.record_max_bandwidth_reject(bandwidth_hz, summary_max_bandwidth)
            if _filter_verbose(verbose):
                where = f" chunk={chunk_idx}" if chunk_idx is not None else ""
                print(
                    f"[SUMMARY BOX REJECT]{where} summary bandwidth {bandwidth_hz:.1f} Hz > "
                    f"max allowed {summary_max_bandwidth:.1f} Hz"
                )
            return False

    if stats:
        stats.record_pass()
    return True


def summary_candidate_passes_max_correlation_threshold(
    max_correlation: float,
    detection_config: dict[str, Any],
    *,
    verbose: bool = False,
    chunk_idx: int | None = None,
    stats: SummaryRejectionStats | None = None,
) -> bool:
    threshold = float(detection_config.get("max_summary_threshold", 0.0) or 0.0)
    if threshold > 0.0 and float(max_correlation) < threshold:
        if stats:
            stats.record_attempt()
            stats.record_max_summary_threshold_reject(float(max_correlation), threshold)
        if _filter_verbose(verbose):
            where = f" chunk={chunk_idx}" if chunk_idx is not None else ""
            print(
                f"[SUMMARY BOX REJECT]{where} summary max correlation {float(max_correlation):.4f} < "
                f"required minimum {threshold:.4f}"
            )
        return False
    return True


def summary_candidate_passes_feature_filters(
    features: dict[str, Any] | None,
    detection_config: dict[str, Any],
    *,
    verbose: bool = False,
    chunk_idx: int | None = None,
) -> bool:
    """Apply generic per-feature inclusive [min, max] bounds.

    Preferred config format:
        "feature_filters": {
            "spectral_spread_hz": [50, 75],
            ...
        }

    Backward compatibility: top-level keys matching feature names and holding 2-item ranges are
    still honored when ``feature_filters`` is absent.
    """
    if not isinstance(features, dict) or not features:
        return True

    loud = _filter_verbose(verbose)
    where = f" chunk={chunk_idx}" if chunk_idx is not None else ""

    raw_feature_filters = detection_config.get("feature_filters")
    if isinstance(raw_feature_filters, dict):
        filter_items = raw_feature_filters.items()
    else:
        filter_items = detection_config.items()

    for key, bounds in filter_items:
        if key not in features:
            continue
        if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
            continue
        try:
            lo = float(bounds[0]) if bounds[0] is not None and str(bounds[0]).strip() != '' else -np.inf
            hi = float(bounds[1]) if bounds[1] is not None and str(bounds[1]).strip() != '' else np.inf
            value = float(features[key])
        except Exception:
            continue
        if value < lo or value > hi:
            if loud:
                print(f"[SUMMARY FEATURE REJECT]{where} {key}={value:.6g} outside inclusive range [{lo:.6g}, {hi:.6g}]")
            return False
    return True


def car_filter_hz_bounds_from_config(dc: dict[str, Any]) -> tuple[float, float] | None:
    """Match ``ganon10._car_filter_hz_bounds``: enabled when max > 0 and min <= max."""
    hi = float(dc.get("car_filter_freq_max_hz", 0.0) or 0.0)
    lo = float(dc.get("car_filter_freq_min_hz", 0.0) or 0.0)
    if hi <= 0.0:
        legacy = dc.get("car_filter_freq_hz")
        if legacy is not None and float(legacy) > 0.0:
            return 0.0, float(legacy)
        return None
    if lo > hi:
        return None
    return lo, hi


def car_filter_freq_max_hz_only(dc: dict[str, Any]) -> float:
    """
    Upper car-filter frequency (Hz) for reporting only: uses ``car_filter_freq_max_hz`` or legacy
    ``car_filter_freq_hz``. Does **not** use ``car_filter_freq_min_hz``.
    """
    hi = float(dc.get("car_filter_freq_max_hz", 0.0) or 0.0)
    if hi > 0.0:
        return hi
    legacy = dc.get("car_filter_freq_hz")
    if legacy is not None and float(legacy) > 0.0:
        return float(legacy)
    return 0.0


def show_outside_summary_detections_enabled(dc: dict[str, Any]) -> bool:
    """True when summary JSON should list gap-filtered peaks outside the cyan summary box (GUI checkbox names)."""
    if bool(dc.get("show_outside_harmonics_summary", False)):
        return True
    if bool(dc.get("show_outside_summary_detections", False)):
        return True
    return str(dc.get("show_outside_harmonics_summary", "")).strip().lower() in ("1", "true", "yes", "on")


def count_gap_filtered_detections_overlapping_car_band(
    raw_detections: list[Any],
    local_times: np.ndarray,
    local_freqs: np.ndarray,
    signal: np.ndarray,
    sample_rate: float,
    detection_config: dict[str, Any],
) -> int:
    """
    Number of gap-only–filtered raw detections whose **frequency bbox** overlaps the configured car band
    (same overlap rule as the car summary flag: ``f_lo <= car_hi and f_hi >= car_lo``). Zero when car band is off.
    """
    bounds = car_filter_hz_bounds_from_config(detection_config)
    if bounds is None:
        return 0
    car_lo, car_hi = bounds
    gap_filtered = filter_detections_duration_bandwidth_gap_only(
        list(raw_detections or []),
        local_times,
        local_freqs,
        signal,
        sample_rate,
        detection_config,
        skip_gap_fraction_check=True,
    )
    lf = np.asarray(local_freqs, dtype=float)
    nf = int(lf.size)
    if nf <= 0:
        return 0
    n = 0
    for det in gap_filtered or []:
        r0 = max(0, min(int(det.bbox_rows[0]), nf - 1))
        r1 = max(0, min(int(det.bbox_rows[1]), nf - 1))
        f_edge0 = float(lf[r0])
        f_edge1 = float(lf[r1])
        f_lo = min(f_edge0, f_edge1)
        f_hi = max(f_edge0, f_edge1)
        if f_lo <= car_hi and f_hi >= car_lo:
            n += 1
    return n


def filter_detections_duration_bandwidth_gap_only(
    detections: list[Any] | None,
    times: np.ndarray,
    freqs: np.ndarray,
    signal: np.ndarray,
    sample_rate: float,
    detection_config: dict[str, Any],
    *,
    skip_gap_fraction_check: bool = False,
) -> list[Any]:
    """
    Duration, bandwidth, optional gap rejection — same as ``ganon10._filter_detections_duration_bandwidth_gap_only``
    but with explicit arrays (no ``self``). Harmonics are not applied here.
    """
    return _filter_detections_duration_bandwidth_gap_core(
        detections,
        times,
        freqs,
        signal,
        sample_rate,
        detection_config,
        skip_gap_fraction_check=skip_gap_fraction_check,
        verbose=False,
    )


def outside_summary_bbox_overlaps_car_band(
    raw_detections: list[Any],
    local_times: np.ndarray,
    local_freqs: np.ndarray,
    chunk_start_time: float,
    sum_t0: float,
    sum_t1: float,
    sum_f0: float,
    sum_f1: float,
    signal: np.ndarray,
    sample_rate: float,
    detection_config: dict[str, Any],
) -> bool:
    """
    ``ganon10._chunk_template_outside_summary_det_bbox_in_car_band``: any gap-only–filtered raw detection whose
    peak is outside the summary box and whose freq bbox overlaps the car Hz band → classify summary as car.
    """
    bounds = car_filter_hz_bounds_from_config(detection_config)
    if bounds is None or not raw_detections:
        return False
    car_lo, car_hi = bounds
    gap_filtered = filter_detections_duration_bandwidth_gap_only(
        list(raw_detections),
        local_times,
        local_freqs,
        signal,
        sample_rate,
        detection_config,
        skip_gap_fraction_check=True,
    )
    lt = np.asarray(local_times, dtype=float)
    lf = np.asarray(local_freqs, dtype=float)
    nf = int(lf.size)
    if nf <= 0:
        return False
    t0s, t1s = float(sum_t0), float(sum_t1)
    f0s, f1s = float(sum_f0), float(sum_f1)
    if t1s < t0s:
        t0s, t1s = t1s, t0s
    if f1s < f0s:
        f0s, f1s = f1s, f0s
    cst = float(chunk_start_time)
    for det in gap_filtered or []:
        pc = max(0, min(int(getattr(det, "peak_col", 0)), len(lt) - 1))
        pr = max(0, min(int(getattr(det, "peak_row", 0)), len(lf) - 1))
        pk_t = float(lt[pc]) + cst
        pk_f = float(lf[pr])
        if (t0s <= pk_t <= t1s) and (f0s <= pk_f <= f1s):
            continue
        r0 = int(det.bbox_rows[0])
        r1 = int(det.bbox_rows[1])
        r0 = max(0, min(r0, nf - 1))
        r1 = max(0, min(r1, nf - 1))
        f_edge0 = float(lf[r0])
        f_edge1 = float(lf[r1])
        f_lo = min(f_edge0, f_edge1)
        f_hi = max(f_edge0, f_edge1)
        if f_lo <= car_hi and f_hi >= car_lo:
            return True
    return False


def collect_summary_member_detection_json_records(
    member_detections: list[Any],
    local_times: np.ndarray,
    local_freqs: np.ndarray,
    chunk_start_time: float,
    recording_start_time: datetime,
) -> list[dict[str, Any]]:
    """JSON-serializable rows for raw detections that make up a summary detection."""
    lt = np.asarray(local_times, dtype=float)
    lf = np.asarray(local_freqs, dtype=float)
    nt = int(lt.size)
    nf = int(lf.size)
    if nt <= 0 or nf <= 0:
        return []
    cst = float(chunk_start_time)
    out: list[dict[str, Any]] = []
    for det in list(member_detections or []):
        bc0 = max(0, min(int(det.bbox_cols[0]), nt - 1))
        bc1 = max(0, min(int(det.bbox_cols[1]), nt - 1))
        r0 = max(0, min(int(det.bbox_rows[0]), nf - 1))
        r1 = max(0, min(int(det.bbox_rows[1]), nf - 1))
        bbox_t0 = float(lt[bc0]) + cst
        bbox_t1 = float(lt[bc1]) + cst
        abs_start = recording_start_time + timedelta(seconds=float(bbox_t0))
        abs_end = recording_start_time + timedelta(seconds=float(bbox_t1))
        start_str = abs_start.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip('0').rstrip('.') + "Z"
        end_str = abs_end.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip('0').rstrip('.') + "Z"
        f_edge0 = float(lf[r0])
        f_edge1 = float(lf[r1])
        bbox_f0 = min(f_edge0, f_edge1)
        bbox_f1 = max(f_edge0, f_edge1)
        row = {
            "start_time": start_str,
            "end_time": end_str,
            "min_freq": float(bbox_f0),
            "max_freq": float(bbox_f1),
        }
        merged_members = getattr(det, 'merged_member_detections', None)
        if merged_members:
            row["MergedFromDetections"] = list(merged_members)
        out.append(row)
    return out


def collect_outside_summary_detection_json_records(
    raw_detections: list[Any],
    local_times: np.ndarray,
    local_freqs: np.ndarray,
    chunk_start_time: float,
    sum_t0: float,
    sum_t1: float,
    sum_f0: float,
    sum_f1: float,
    signal: np.ndarray,
    sample_rate: float,
    detection_config: dict[str, Any],
) -> list[dict[str, Any]]:
    """JSON-serializable rows for detections whose peak lies outside the summary rectangle (orange rule)."""
    gap_filtered = filter_detections_duration_bandwidth_gap_only(
        list(raw_detections or []),
        local_times,
        local_freqs,
        signal,
        sample_rate,
        detection_config,
        skip_gap_fraction_check=True,
    )
    lt = np.asarray(local_times, dtype=float)
    lf = np.asarray(local_freqs, dtype=float)
    nf = int(lf.size)
    if nf <= 0:
        return []
    t0s, t1s = float(sum_t0), float(sum_t1)
    f0s, f1s = float(sum_f0), float(sum_f1)
    if t1s < t0s:
        t0s, t1s = t1s, t0s
    if f1s < f0s:
        f0s, f1s = f1s, f0s
    cst = float(chunk_start_time)
    out: list[dict[str, Any]] = []
    for det in gap_filtered or []:
        pc = max(0, min(int(getattr(det, "peak_col", 0)), len(lt) - 1))
        pr = max(0, min(int(getattr(det, "peak_row", 0)), len(lf) - 1))
        pk_t = float(lt[pc]) + cst
        pk_f = float(lf[pr])
        if (t0s <= pk_t <= t1s) and (f0s <= pk_f <= f1s):
            continue
        bc0 = max(0, min(int(det.bbox_cols[0]), len(lt) - 1))
        bc1 = max(0, min(int(det.bbox_cols[1]), len(lt) - 1))
        r0 = max(0, min(int(det.bbox_rows[0]), nf - 1))
        r1 = max(0, min(int(det.bbox_rows[1]), nf - 1))
        bbox_t0 = float(lt[bc0]) + cst
        bbox_t1 = float(lt[bc1]) + cst
        f_edge0 = float(lf[r0])
        f_edge1 = float(lf[r1])
        bbox_f0 = min(f_edge0, f_edge1)
        bbox_f1 = max(f_edge0, f_edge1)
        out.append(
            {
                "PeakTimeSecFromRecordingStart": float(pk_t),
                "PeakHz": float(pk_f),
                "CorrelationPeak": float(getattr(det, "peak_value", 0.0)),
                "BboxTimeStartSec": float(bbox_t0),
                "BboxTimeEndSec": float(bbox_t1),
                "BboxFreqMinHz": float(bbox_f0),
                "BboxFreqMaxHz": float(bbox_f1),
            }
        )
    return out


def count_outside_summary_detections_below_car_filter_freq_max_hz(
    raw_detections: list[Any],
    local_times: np.ndarray,
    local_freqs: np.ndarray,
    chunk_start_time: float,
    sum_t0: float,
    sum_t1: float,
    sum_f0: float,
    sum_f1: float,
    signal: np.ndarray,
    sample_rate: float,
    detection_config: dict[str, Any],
) -> int:
    """
    Gap-only–filtered raw detections whose **peak** is outside the summary rectangle and whose peak
    frequency is strictly below ``car_filter_freq_max_hz`` (legacy ``car_filter_freq_hz`` if max unset).
    ``car_filter_freq_min_hz`` is ignored.
    """
    car_hi = car_filter_freq_max_hz_only(detection_config)
    if car_hi <= 0.0:
        return 0
    gap_filtered = filter_detections_duration_bandwidth_gap_only(
        list(raw_detections or []),
        local_times,
        local_freqs,
        signal,
        sample_rate,
        detection_config,
        skip_gap_fraction_check=True,
    )
    lt = np.asarray(local_times, dtype=float)
    lf = np.asarray(local_freqs, dtype=float)
    nf = int(lf.size)
    if nf <= 0:
        return 0
    t0s, t1s = float(sum_t0), float(sum_t1)
    f0s, f1s = float(sum_f0), float(sum_f1)
    if t1s < t0s:
        t0s, t1s = t1s, t0s
    if f1s < f0s:
        f0s, f1s = f1s, f0s
    cst = float(chunk_start_time)
    n = 0
    for det in gap_filtered or []:
        pc = max(0, min(int(getattr(det, "peak_col", 0)), len(lt) - 1))
        pr = max(0, min(int(getattr(det, "peak_row", 0)), len(lf) - 1))
        pk_t = float(lt[pc]) + cst
        pk_f = float(lf[pr])
        if (t0s <= pk_t <= t1s) and (f0s <= pk_f <= f1s):
            continue
        if pk_f < car_hi:
            n += 1
    return n


def largest_bbox_freq_gap_between_detections_hz(
    detections: list[Any] | None,
    local_freqs: np.ndarray,
) -> float:
    """
    Largest positive Hz gap between adjacent detection bbox frequency spans.

    For each detection, its bbox span is [min(freq[bbox_row0], freq[bbox_row1]),
    max(freq[bbox_row0], freq[bbox_row1])]. Spans are sorted by lower edge; the
    gap between two adjacent spans is ``next_low - current_high``. Overlaps/touches
    contribute zero.
    """
    rows = list(detections or [])
    if len(rows) < 2:
        return 0.0
    lf = np.asarray(local_freqs, dtype=float)
    nf = int(lf.size)
    if nf <= 0:
        return 0.0
    spans: list[tuple[float, float]] = []
    for det in rows:
        r0 = max(0, min(int(det.bbox_rows[0]), nf - 1))
        r1 = max(0, min(int(det.bbox_rows[1]), nf - 1))
        f0 = float(lf[r0])
        f1 = float(lf[r1])
        spans.append((min(f0, f1), max(f0, f1)))
    if len(spans) < 2:
        return 0.0
    spans.sort(key=lambda x: (x[0], x[1]))
    max_gap = 0.0
    cur_high = spans[0][1]
    for low, high in spans[1:]:
        gap = float(low - cur_high)
        if gap > max_gap:
            max_gap = gap
        if high > cur_high:
            cur_high = high
    return float(max_gap)


def _summary_raw_detection_largest_hz_gap_range(
    detection_config: dict[str, Any], *, verbose: bool = False
) -> tuple[float, float] | None:
    """
    Parse ``summary_raw_detection_largest_hz_gap``: ``[low, high]`` inclusive Hz range.

    If the key is missing, malformed, non-finite bounds, or ``low > high``, returns
    ``None`` (no filtering). Warnings only when ``verbose`` is true.
    """
    raw = detection_config.get("summary_raw_detection_largest_hz_gap")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        if verbose:
            print(
                "[SUMMARY] summary_raw_detection_largest_hz_gap must be a two-element "
                "[low, high] array; ignoring Hz-gap filter."
            )
        return None
    try:
        lo = float(raw[0])
        hi = float(raw[1])
    except (TypeError, ValueError):
        if verbose:
            print(
                "[SUMMARY] summary_raw_detection_largest_hz_gap bounds are not numeric; "
                "ignoring Hz-gap filter."
            )
        return None
    if not (np.isfinite(lo) and np.isfinite(hi)):
        if verbose:
            print("[SUMMARY] summary_raw_detection_largest_hz_gap bounds must be finite; ignoring Hz-gap filter.")
        return None
    if lo > hi:
        if verbose:
            print(
                f"[SUMMARY] summary_raw_detection_largest_hz_gap: low ({lo}) > high ({hi}); "
                "ignoring Hz-gap filter."
            )
        return None
    return (lo, hi)


def _summary_hz_gap_allowed_by_config(
    gap_hz: float,
    detection_config: dict[str, Any],
    *,
    verbose: bool,
    context: str,
    stats: SummaryRejectionStats | None = None,
) -> bool:
    """Return False when a configured inclusive ``[low, high]`` range rejects ``gap_hz``."""
    rng = _summary_raw_detection_largest_hz_gap_range(detection_config, verbose=verbose)
    if rng is None:
        return True
    lo, hi = rng
    g = float(gap_hz)
    ok = lo <= g <= hi
    if not ok:
        if stats:
            stats.record_hz_gap_reject(g, (lo, hi))
        if verbose:
            print(
                f"[SUMMARY] reject {context}: summary_raw_detection_largest_hz_gap={g:.6g} Hz "
                f"outside inclusive range [{lo:g}, {hi:g}] Hz."
            )
    return ok


def _features_with_summary_raw_detection_largest_hz_gap(
    features: dict[str, float] | None,
    gap_hz: float,
) -> dict[str, float]:
    """Shallow-copy feature dict and set ``summary_raw_detection_largest_hz_gap`` for TP model + JSON."""
    out = dict(features or {})
    out["summary_raw_detection_largest_hz_gap"] = float(gap_hz)
    return out


def compute_summary_threshold_fill_metrics(
    corr_full_matrix: Any,
    member_detections: list[Any] | None,
    *,
    threshold: float,
) -> tuple[float | None, int | None, int | None]:
    """Return (percent, above_count, total_finite_count) using the union of member detection boxes.

    This counts correlation-map cells covered by the member detections' bbox index ranges,
    which aligns with the detections that formed the accepted summary.
    """
    if threshold <= 0.0:
        return None, None, None
    try:
        corr = np.asarray(corr_full_matrix, dtype=float)
    except Exception:
        return None, None, None
    if corr.ndim != 2 or corr.size == 0:
        return None, None, None
    detections = list(member_detections or [])
    if not detections:
        return None, None, None
    mask = np.zeros(corr.shape, dtype=bool)
    n_rows, n_cols = corr.shape
    for det in detections:
        try:
            c0, c1 = int(det.bbox_cols[0]), int(det.bbox_cols[1])
            r0, r1 = int(det.bbox_rows[0]), int(det.bbox_rows[1])
        except Exception:
            continue
        c_lo = max(0, min(c0, c1, n_cols - 1))
        c_hi = max(0, min(max(c0, c1), n_cols - 1))
        r_lo = max(0, min(r0, r1, n_rows - 1))
        r_hi = max(0, min(max(r0, r1), n_rows - 1))
        if r_hi < r_lo or c_hi < c_lo:
            continue
        mask[r_lo:r_hi + 1, c_lo:c_hi + 1] = True
    if not np.any(mask):
        return None, None, None
    covered = corr[mask]
    finite = np.isfinite(covered)
    finite_count = int(np.count_nonzero(finite))
    if finite_count <= 0:
        return None, None, None
    above = int(np.count_nonzero(covered[finite] >= float(threshold)))
    pct = 100.0 * float(above) / float(finite_count)
    return pct, above, finite_count


def build_summary_candidate_with_car_and_outside(
    *,
    chunk_idx: int,
    start_seconds: float,
    end_seconds: float,
    min_freq: float,
    max_freq: float,
    correlation: float,
    station: str,
    network: str,
    channel: str,
    features: dict[str, float],
    prob_tp: float | None,
    start_time: datetime,
    raw_detections: list[Any] | None,
    times: np.ndarray,
    freqs: np.ndarray,
    corr_matrix: np.ndarray | None,
    signal: np.ndarray,
    sample_rate: float,
    dc: dict[str, Any],
    sum_t0: float,
    sum_t1: float,
    sum_f0: float,
    sum_f1: float,
    chunk_start_time: float,
    summary_member_detections: list[Any] | None = None,
    prob_tp_stage1: float | None = None,
    prob_tp_stage2: float | None = None,
    spectrogram_render: dict[str, Any] | None = None,
) -> SummaryCandidate:
    """``sum_*`` are summary rectangle bounds in the same time frame as ``times[col] + chunk_start_time``."""
    raw = list(raw_detections or [])
    members = list(summary_member_detections if summary_member_detections is not None else raw)
    n_raw = len(members)
    largest_hz_gap = largest_bbox_freq_gap_between_detections_hz(members, freqs)
    features_with_gap = dict(features or {})
    features_with_gap["summary_raw_detection_largest_hz_gap"] = float(largest_hz_gap)
    is_car = outside_summary_bbox_overlaps_car_band(
        raw,
        times,
        freqs,
        chunk_start_time,
        sum_t0,
        sum_t1,
        sum_f0,
        sum_f1,
        signal,
        sample_rate,
        dc,
    )
    platform = "car" if is_car else "thing"
    car_band_count = count_gap_filtered_detections_overlapping_car_band(
        raw, times, freqs, signal, sample_rate, dc
    )
    below_car_max_count = count_outside_summary_detections_below_car_filter_freq_max_hz(
        raw,
        times,
        freqs,
        chunk_start_time,
        sum_t0,
        sum_t1,
        sum_f0,
        sum_f1,
        signal,
        sample_rate,
        dc,
    )
    individual = collect_summary_member_detection_json_records(
        members,
        times,
        freqs,
        chunk_start_time,
        start_time,
    )
    harmonic_family_metadata = _infer_cli_harmonic_metadata(
        members,
        times,
        freqs,
        chunk_start_time,
        start_time,
        dc,
    )
    summary_threshold = float(dc.get("max_summary_threshold", 0.0) or 0.0)
    (
        summary_threshold_fill_percentage,
        summary_threshold_above_count,
        summary_threshold_total_cell_count,
    ) = compute_summary_threshold_fill_metrics(
        corr_full_matrix=corr_matrix,
        member_detections=members,
        threshold=summary_threshold,
    )
    outside: list[dict[str, Any]] | None = None
    if show_outside_summary_detections_enabled(dc):
        rows = collect_outside_summary_detection_json_records(
            raw,
            times,
            freqs,
            chunk_start_time,
            sum_t0,
            sum_t1,
            sum_f0,
            sum_f1,
            signal,
            sample_rate,
            dc,
        )
        outside = rows if rows else None
    return SummaryCandidate(
        chunk_idx=chunk_idx,
        start_seconds=start_seconds,
        end_seconds=end_seconds,
        min_freq=min_freq,
        max_freq=max_freq,
        correlation=correlation,
        station=station,
        network=network,
        channel=channel,
        features=features_with_gap,
        platform=platform,
        prob_tp=prob_tp,
        prob_tp_stage1=prob_tp_stage1,
        prob_tp_stage2=prob_tp_stage2,
        summary_raw_detection_count=n_raw,
        summary_threshold_fill_percentage=summary_threshold_fill_percentage,
        summary_threshold_above_count=summary_threshold_above_count,
        summary_threshold_total_cell_count=summary_threshold_total_cell_count,
        individual_detections=individual,
        harmonic_family_metadata=harmonic_family_metadata,
        outside_summary_detections=outside,
        car_band_overlapping_detection_count=car_band_count,
        outside_summary_below_car_filter_freq_max_hz_count=below_car_max_count,
        spectrogram_render=spectrogram_render,
    )


def _allow_multiple_detections_per_chunk(detection_config: dict[str, Any] | None) -> bool:
    if not isinstance(detection_config, dict):
        return True
    return bool(detection_config.get("allow_multiple_detections_per_chunk", True))


def _merge_overlapping_filtered_detections(
    detections: list[Any],
    times: np.ndarray,
    freqs: np.ndarray,
    detection_config: dict[str, Any] | None,
) -> list[Any]:
    if not detections:
        return []
    dc = detection_config or {}
    if not bool(dc.get("merge_overlapping_filtered_detections", False)):
        return list(detections)
    
    # Get both parameters
    require_time_overlap = _require_time_overlap_for_summary_groups(dc)
    center_tol_hz = float(dc.get("merge_filtered_detections_center_freq_hz", 0.0) or 0.0)
    if center_tol_hz <= 0.0:
        return list(detections)


    def _merge_group(group: list[Any]) -> Any:
        base = copy.copy(group[0])
        c0 = min(int(min(det.bbox_cols)) for det in group)
        c1 = max(int(max(det.bbox_cols)) for det in group)
        r0 = min(int(min(det.bbox_rows)) for det in group)
        r1 = max(int(max(det.bbox_rows)) for det in group)
        best = max(group, key=lambda d: float(getattr(d, 'peak_value', float('-inf'))))
        base.bbox_cols = (c0, c1)
        base.bbox_rows = (r0, r1)
        base.peak_col = int(getattr(best, 'peak_col', c0))
        base.peak_row = int(getattr(best, 'peak_row', r0))
        base.peak_value = float(getattr(best, 'peak_value', 0.0))
        region_h = max(1, r1 - r0 + 1)
        region_w = max(1, c1 - c0 + 1)
        merged_mask = np.zeros((region_h, region_w), dtype=bool)
        merged_records: list[dict[str, Any]] = []
        for det in group:
            dc0, dc1 = int(min(det.bbox_cols)), int(max(det.bbox_cols))
            dr0, dr1 = int(min(det.bbox_rows)), int(max(det.bbox_rows))
            mask = np.asarray(getattr(det, 'region_mask', None), dtype=bool)
            expected_shape = (max(1, dr1 - dr0 + 1), max(1, dc1 - dc0 + 1))
            if mask.ndim != 2 or mask.shape != expected_shape:
                mask = np.ones(expected_shape, dtype=bool)
            rr0 = max(0, dr0 - r0)
            cc0 = max(0, dc0 - c0)
            rr1 = min(region_h, rr0 + mask.shape[0])
            cc1 = min(region_w, cc0 + mask.shape[1])
            merged_mask[rr0:rr1, cc0:cc1] |= mask[: rr1 - rr0, : cc1 - cc0]
            merged_records.append({
                'bbox_cols': [dc0, dc1],
                'bbox_rows': [dr0, dr1],
                'peak_col': int(getattr(det, 'peak_col', dc0)),
                'peak_row': int(getattr(det, 'peak_row', dr0)),
                'peak_value': float(getattr(det, 'peak_value', 0.0)),
            })
        base.region_mask = merged_mask
        base.merged_member_detections = merged_records
        return base

    # Main merge logic - combine by center freq, then filter by time overlap
    ordered = sorted(list(detections), key=lambda det: _detection_center_freq_hz(det, freqs))
    groups: list[list[Any]] = []
    group_centers: list[float] = []
    
    for det in ordered:
        cf = _detection_center_freq_hz(det, freqs)
        placed = False
        
        for idx, center in enumerate(group_centers):
            # Check center frequency proximity
            if abs(cf - center) <= center_tol_hz:
                # If require_time_overlap is True, also check time overlap
                if require_time_overlap:
                    # Must overlap with at least one detection in the group
                    if any(_detection_time_overlaps(det, existing, times) for existing in groups[idx]):
                        groups[idx].append(det)
                        vals = [_detection_center_freq_hz(x, freqs) for x in groups[idx]]
                        group_centers[idx] = float(np.mean(vals)) if vals else center
                        placed = True
                        break
                else:
                    # Old behavior - just center freq
                    groups[idx].append(det)
                    vals = [_detection_center_freq_hz(x, freqs) for x in groups[idx]]
                    group_centers[idx] = float(np.mean(vals)) if vals else center
                    placed = True
                    break
                    
        if not placed:
            groups.append([det])
            group_centers.append(cf)

    changed = sum(1 for g in groups if len(g) > 1)
    merged = [_merge_group(g) if len(g) > 1 else g[0] for g in groups]
    
    mode_str = "center-freq + time-overlap" if require_time_overlap else "center-freq only"
    if changed:
        print(f"[DET MERGE] merged {len(detections)} filtered detections into {len(merged)} using {mode_str}, threshold {center_tol_hz:.3f} Hz")
    
    return merged



def _require_time_overlap_for_summary_groups(detection_config: dict[str, Any] | None) -> bool:
    if not isinstance(detection_config, dict):
        return True
    return bool(detection_config.get("require_time_overlap_for_summary_detection", True))


def _detection_bbox_bounds(det: Any) -> tuple[int, int, int, int]:
    c0, c1 = getattr(det, "bbox_cols", (0, 0))
    r0, r1 = getattr(det, "bbox_rows", (0, 0))
    c0 = int(min(c0, c1))
    c1 = int(max(c0, c1))
    r0 = int(min(r0, r1))
    r1 = int(max(r0, r1))
    return c0, c1, r0, r1


def _detection_center_freq_hz(det: Any, freqs: np.ndarray) -> float:
    f_axis = np.asarray(freqs, dtype=float)
    _c0, _c1, r0, r1 = _detection_bbox_bounds(det)
    if f_axis.size == 0:
        return 0.5 * float(r0 + r1)
    r0 = max(0, min(r0, len(f_axis) - 1))
    r1 = max(0, min(r1, len(f_axis) - 1))
    return 0.5 * (float(f_axis[r0]) + float(f_axis[r1]))


def _detection_time_bounds(
    det: Any,
    times: np.ndarray,
    *,
    chunk_start_time: float = 0.0,
    use_peak_fallback: bool = False,
) -> tuple[float, float]:
    t_axis = np.asarray(times, dtype=float)
    c0, c1, _r0, _r1 = _detection_bbox_bounds(det)
    if t_axis.size > 0:
        c0 = max(0, min(c0, len(t_axis) - 1))
        c1 = max(0, min(c1, len(t_axis) - 1))
        return float(t_axis[c0]) + float(chunk_start_time), float(t_axis[c1]) + float(chunk_start_time)
    if use_peak_fallback:
        peak_col = int(getattr(det, "peak_col", 0) or 0)
        if t_axis.size > 0:
            peak_col = max(0, min(peak_col, len(t_axis) - 1))
            peak_t = float(t_axis[peak_col]) + float(chunk_start_time)
        else:
            peak_t = float(chunk_start_time)
        return peak_t, peak_t
    return float(chunk_start_time), float(chunk_start_time)


def _detection_time_overlaps(det1: Any, det2: Any, times: np.ndarray, *, chunk_start_time: float = 0.0) -> bool:
    t1_start, t1_end = _detection_time_bounds(det1, times, chunk_start_time=chunk_start_time)
    t2_start, t2_end = _detection_time_bounds(det2, times, chunk_start_time=chunk_start_time)
    return not (t1_end < t2_start or t2_end < t1_start)


def _group_chunk_detections_by_overlapping_time(detections: list[Any], times: np.ndarray, *, chunk_start_time: float = 0.0) -> list[list[Any]]:
    """Group detections into overlap-connected time clusters, including singletons."""
    if not detections:
        return []


    ordered = sorted(detections, key=lambda det: _detection_time_bounds(det, times, chunk_start_time=chunk_start_time, use_peak_fallback=True)[0])
    groups: list[list[Any]] = []
    current: list[Any] = []
    current_end: float | None = None

    for det in ordered:
        start_t, end_t = _detection_time_bounds(det, times, chunk_start_time=chunk_start_time, use_peak_fallback=True)
        if end_t < start_t:
            start_t, end_t = end_t, start_t
        if not current:
            current = [det]
            current_end = end_t
            continue
        if current_end is not None and start_t <= current_end:
            current.append(det)
            current_end = max(float(current_end), float(end_t))
        else:
            if current:
                groups.append(list(current))
            current = [det]
            current_end = end_t

    if current:
        groups.append(list(current))

    return groups


def _group_detections_by_sequential_frequency_overlap(
    detections: list[Any], 
    times: np.ndarray,
    freqs: np.ndarray,
    detection_config: dict[str, Any] | None,
) -> list[list[Any]]:
    """
    Group detections by sequential frequency overlap.
    
    Detections are sorted by center frequency. Sequential detections
    in frequency order must overlap in time to remain in the same group.
    When time overlap is broken, a new summary group starts.
    
    This enforces a "continuous harmonic ladder" where each harmonic
    must temporally connect to the previous one.
    """
    if not detections:
        return []
        
    dc = detection_config or {}
    if not bool(dc.get("require_sequential_frequency_time_overlap", False)):
        # Fall back to standard time-overlap grouping
        return _group_chunk_detections_by_overlapping_time(
            detections, times, chunk_start_time=0.0
        )
    
    # Sort by center frequency (ascending)
    ordered = sorted(list(detections), key=lambda det: _detection_center_freq_hz(det, freqs))
    
    # Build groups by checking sequential overlap
    groups: list[list[Any]] = []
    current: list[Any] = []
    
    for det in ordered:
        if not current:
            # Start first group
            current = [det]
        elif _detection_time_overlaps(current[-1], det, times):
            # Overlaps with previous detection in frequency order
            current.append(det)
        else:
            # No overlap - start new group
            if current:
                groups.append(list(current))
            current = [det]
    
    # Add final group
    if current:
        groups.append(list(current))
    
    return groups


def _try_summary_candidate_from_chunk_result(
    result: dict[str, Any],
    ctx: RuntimeContext,
    harmonic_spec: HarmonicSpec | None,
    run_features: bool,
    args: argparse.Namespace,
) -> list[SummaryCandidate]:
    """Return zero or more SummaryCandidate values for overlap-connected groups in this chunk."""
    if _detection_verbose_logs():
        _dvprint(
            f"[CHUNK ANALYZE] {_chunk_label(int(result.get('chunk_idx', -1)))} "
            f"chunk_start_time={float(result.get('chunk_start_time', 0.0)):.3f}s"
        )
    local_times = np.asarray(result["times_local"])
    local_freqs = np.asarray(result["freqs"])
    raw_worker_detections: list[Any] = list(result.get("detections") or [])
    local_detections = list(raw_worker_detections)
    real_signal_chunk = np.asarray(result["real_signal_chunk"])
    display_sxx_db = np.asarray(result["display_sxx_db"])
    raw_sxx_db = result.get("raw_sxx_db")
    feature_grid = np.asarray(raw_sxx_db) if raw_sxx_db is not None else display_sxx_db
    chunk_start_time = float(result["chunk_start_time"])

    if _detection_verbose_logs():
        _dvprint(
            f"[CHUNK ANALYZE] {_chunk_label(int(result.get('chunk_idx', -1)))} raw_detector_count={len(raw_worker_detections)}"
        )
    local_detections = filter_detections_for_chunk(
        detections=local_detections,
        times=local_times,
        freqs=local_freqs,
        corr_matrix=result.get("stacked_corr_matrix"),
        signal=real_signal_chunk,
        sample_rate=ctx.sample_rate,
        detection_config=ctx.detection_config,
        harmonic_spec=harmonic_spec,
        verbose=args.verbose,
        skip_gap_fraction_check=bool(ctx.source_kind == "ndc"),
    )
    if _detection_verbose_logs():
        _dvprint(
            f"[CHUNK ANALYZE] {_chunk_label(int(result.get('chunk_idx', -1)))} post_filter_count={len(local_detections)}"
        )
    local_detections = _merge_overlapping_filtered_detections(
        local_detections,
        local_times,
        local_freqs,
        ctx.detection_config,
    )
    if not local_detections:
        _dvprint(f"[SUMMARY REJECT] {_chunk_label(int(result.get('chunk_idx', -1)))} no detections survived filter_detections_for_chunk")
        return []

    if _allow_multiple_detections_per_chunk(ctx.detection_config):
        summary_groups = _group_detections_by_sequential_frequency_overlap(
            local_detections,
            local_times,
            local_freqs,
            ctx.detection_config,
        )
    else:
        summary_groups = [list(local_detections)] if local_detections else []
    if not summary_groups:
        _dvprint(
            f"[SUMMARY REJECT] {_chunk_label(int(result.get('chunk_idx', -1)))} no overlapping-time detection groups"
        )
        return []

    candidates: list[SummaryCandidate] = []
    dc = ctx.detection_config
    accept_low_tp = bool(getattr(args, "emit_summary_json_despite_tp_threshold", False))

    for group_idx, summary_group in enumerate(summary_groups):
        print(
            f"[SUMMARY GROUP] {_chunk_label(int(result['chunk_idx']))} group={group_idx} "
            f"member_detections={len(summary_group)} raw_chunk_detections={len(raw_worker_detections)}"
        )
        start_s_local = min(float(local_times[d.bbox_cols[0]]) for d in summary_group)
        end_s_local = max(float(local_times[d.bbox_cols[1]]) for d in summary_group)
        min_row = min(d.bbox_rows[0] for d in summary_group)
        max_row = max(d.bbox_rows[1] for d in summary_group)
        min_row = max(0, min(min_row, len(local_freqs) - 1))
        max_row = max(0, min(max_row, len(local_freqs) - 1))
        min_f = float(local_freqs[min_row])
        max_f = float(local_freqs[max_row])
        max_corr = max(float(d.peak_value) for d in summary_group)
        print(
            f"[SUMMARY GROUP] {_chunk_label(int(result['chunk_idx']))} group={group_idx} "
            f"max_corr={float(max_corr):.4f} min_f={float(min_f):.1f}Hz max_f={float(max_f):.1f}Hz"
        )
        if not summary_candidate_passes_max_correlation_threshold(
            max_corr, dc, verbose=args.verbose, chunk_idx=int(result["chunk_idx"]), stats=ctx.rejection_stats
        ):
            _dvprint(
                f"[SUMMARY REJECT] {_chunk_label(int(result['chunk_idx']))} group={group_idx} summary max correlation filter rejected max_corr={float(max_corr):.4f}"
            )
            continue
        print(f"[SUMMARY GROUP] {_chunk_label(int(result['chunk_idx']))} group={group_idx} passed=max_correlation")
        if not summary_candidate_passes_filters(
            min_f, dc, verbose=args.verbose, chunk_idx=int(result["chunk_idx"]), max_freq=max_f, stats=ctx.rejection_stats
        ):
            _dvprint(
                f"[SUMMARY REJECT] {_chunk_label(int(result['chunk_idx']))} group={group_idx} summary box frequency filter rejected min_freq={float(min_f):.1f}Hz"
            )
            continue

        gap_hz = float(largest_bbox_freq_gap_between_detections_hz(summary_group, local_freqs))
        cctx = f"chunk {int(result['chunk_idx'])} summary group {group_idx} (CLI)"
        print(f"[SUMMARY GROUP] {_chunk_label(int(result['chunk_idx']))} group={group_idx} passed=summary_filters gap_hz={float(gap_hz):.6g}")
        if not _summary_hz_gap_allowed_by_config(gap_hz, dc, verbose=args.verbose, context=cctx, stats=ctx.rejection_stats):
            _dvprint(
                f"[SUMMARY REJECT] {_chunk_label(int(result['chunk_idx']))} group={group_idx} summary_raw_detection_largest_hz_gap={float(gap_hz):.6g} rejected by config"
            )
            continue

        if run_features:
            min_col = int(np.searchsorted(local_times, start_s_local))
            max_col = int(np.searchsorted(local_times, end_s_local))
            min_col = max(0, min(min_col, len(local_times) - 1))
            max_col = max(0, min(max_col, len(local_times) - 1))
            features = compute_summary_features_from_arrays(
                display_sxx_db=feature_grid,
                times=local_times,
                freqs=local_freqs,
                min_col=min_col,
                max_col=max_col,
                min_row=min_row,
                max_row=max_row,
                chunk_detections=summary_group,
                real_signal_chunk=real_signal_chunk,
                sample_rate=ctx.sample_rate,
                start_seconds=float(start_s_local),
                end_seconds=float(end_s_local),
                feature_fmin_hz=dc.get("feature_freq_min_hz"),
                feature_fmax_hz=dc.get("feature_freq_max_hz"),
                corr_full_matrix=result.get("stacked_corr_matrix"),
                corr_full_times=local_times,
                corr_full_freqs=local_freqs,
            )
        else:
            features = {}
        features = _features_with_summary_raw_detection_largest_hz_gap(features, gap_hz)
        print(f"[SUMMARY GROUP] {_chunk_label(int(result['chunk_idx']))} group={group_idx} passed=hz_gap feature_count={len(features)}")
        if not summary_candidate_passes_feature_filters(
            features,
            dc,
            verbose=args.verbose,
            chunk_idx=int(result["chunk_idx"]),
        ):
            _dvprint(f"[SUMMARY REJECT] {_chunk_label(int(result['chunk_idx']))} group={group_idx} rejected by generic feature bounds")
            continue
        print(f"[SUMMARY GROUP] {_chunk_label(int(result['chunk_idx']))} group={group_idx} passed=feature_filters")
        ok_ml, ml_prob, p1, p2 = tp_model_evaluate_summary(
            features,
            dc,
            ctx.detection_config_path,
            cctx,
            accept_below_threshold=accept_low_tp,
        )
        if not ok_ml:
            print(
                f"[SUMMARY GROUP] {_chunk_label(int(result['chunk_idx']))} group={group_idx} "
                f"rejected=tp_model prob_tp={ml_prob if ml_prob is not None else 'NA'} "
                f"prob_tp_stage1={p1 if p1 is not None else 'NA'} prob_tp_stage2={p2 if p2 is not None else 'NA'}"
            )
            _dvprint(
                f"[SUMMARY REJECT] {_chunk_label(int(result['chunk_idx']))} group={group_idx} TP model rejected summary prob_tp={ml_prob if ml_prob is not None else 'NA'}"
            )
            continue

        harmonic_meta_preview = _infer_cli_harmonic_metadata(
            summary_group,
            local_times,
            local_freqs,
            float(chunk_start_time),
            ctx.start_time,
            dc,
        )
        best_family_preview = harmonic_meta_preview.get("best_family") if isinstance(harmonic_meta_preview, dict) else None
        harmonic_line_freqs_hz: list[float] = []
        harmonic_line_label = None
        if isinstance(best_family_preview, dict):
            family_name = str(best_family_preview.get("signal_name", "") or "").strip()
            members = list(best_family_preview.get("members") or [])
            for member in members:
                try:
                    cf = float(member.get("center_f_hz"))
                except (TypeError, ValueError):
                    continue
                if np.isfinite(cf):
                    harmonic_line_freqs_hz.append(cf)
            harmonic_line_freqs_hz = sorted(set(float(x) for x in harmonic_line_freqs_hz if np.isfinite(x)))
            if family_name:
                harmonic_line_label = family_name
        individual = collect_summary_member_detection_json_records(
            summary_group,
            local_times,
            local_freqs,
            float(chunk_start_time),
            ctx.start_time,
        )
        render_info = _summary_render_info(
            spectrogram_db=display_sxx_db,
            freqs=local_freqs,
            times_sec=local_times + chunk_start_time,
            detection_start_sec=float(start_s_local + chunk_start_time),
            detection_end_sec=float(end_s_local + chunk_start_time),
            min_freq_hz=float(min_f),
            max_freq_hz=float(max_f),
            station=str(ctx.station or "unknown_station"),
            channel=str(ctx.channel),
            recording_start_utc=ctx.start_time,
            annotation_lines=_build_render_annotation_lines(
                start_time_utc=ctx.start_time + timedelta(seconds=float(start_s_local + chunk_start_time)),
                correlation=float(max_corr),
                features=features,
                detection_config=dc,
                prob_tp_stage1=p1,
                prob_tp_stage2=p2,
                primary_harmonic_family=best_family_preview if isinstance(best_family_preview, dict) else None,
            ),
            harmonic_line_freqs_hz=harmonic_line_freqs_hz,
            harmonic_line_label=harmonic_line_label,
            correlation_matrix=result.get("stacked_corr_matrix"),
            individual_detections=individual,
        )

        sum_t0 = float(start_s_local + chunk_start_time)
        sum_t1 = float(end_s_local + chunk_start_time)
        cand = build_summary_candidate_with_car_and_outside(
            chunk_idx=int(result["chunk_idx"]),
            start_seconds=sum_t0,
            end_seconds=sum_t1,
            min_freq=min_f,
            max_freq=max_f,
            correlation=max_corr,
            station=ctx.station or "unknown_station",
            network=ctx.network,
            channel=ctx.channel,
            features=features,
            prob_tp=ml_prob,
            start_time=ctx.start_time,
            prob_tp_stage1=p1,
            prob_tp_stage2=p2,
            raw_detections=raw_worker_detections,
            summary_member_detections=summary_group,
            times=local_times,
            freqs=local_freqs,
            corr_matrix=result.get("stacked_corr_matrix"),
            signal=real_signal_chunk,
            sample_rate=ctx.sample_rate,
            dc=dc,
            sum_t0=sum_t0,
            sum_t1=sum_t1,
            sum_f0=min_f,
            sum_f1=max_f,
            chunk_start_time=float(chunk_start_time),
            spectrogram_render=render_info,
        )
        print(
            f"[SUMMARY GROUP] {_chunk_label(int(result['chunk_idx']))} group={group_idx} "
            f"accepted=candidate_created prob_tp={ml_prob if ml_prob is not None else 'NA'}"
        )
        _log_candidate_accept(cand)
        candidates.append(cand)

    return candidates



def valid_chunk_indices(candidates: list[SummaryCandidate], min_consecutive: int) -> set[int]:
    if min_consecutive <= 1:
        return {c.chunk_idx for c in candidates}
    candidate_indices = sorted(c.chunk_idx for c in candidates)
    runs: list[list[int]] = []
    current_run: list[int] = []
    for idx in candidate_indices:
        if not current_run or idx == current_run[-1] + 1:
            current_run.append(idx)
        else:
            if len(current_run) >= min_consecutive:
                runs.append(current_run)
            current_run = [idx]
    if len(current_run) >= min_consecutive:
        runs.append(current_run)
    valid: set[int] = set()
    for run in runs:
        valid.update(run)
    return valid


def _log_post_filter_candidate_drops(
    all_candidates: list[SummaryCandidate],
    kept_candidates: list[SummaryCandidate],
    *,
    min_consecutive: int,
) -> None:
    all_list = list(all_candidates or [])
    kept_list = list(kept_candidates or [])
    if not all_list:
        return
    kept_keys = {
        (
            int(c.chunk_idx),
            float(c.start_seconds),
            float(c.end_seconds),
            float(c.min_freq),
            float(c.max_freq),
        )
        for c in kept_list
    }
    dropped = []
    for cand in all_list:
        key = (
            int(cand.chunk_idx),
            float(cand.start_seconds),
            float(cand.end_seconds),
            float(cand.min_freq),
            float(cand.max_freq),
        )
        if key not in kept_keys:
            dropped.append(cand)
    if not dropped:
        return
    print("[SUMMARY POST-FILTER REJECTIONS]")
    print(
        f"  Dropped {len(dropped)} candidate(s) after summary filters due to "
        f"min_consecutive_chunks={int(min_consecutive)}"
    )
    for cand in dropped:
        print(
            f"  [SUMMARY REJECT POST] chunk={int(cand.chunk_idx)} "
            f"t={float(cand.start_seconds):.3f}-{float(cand.end_seconds):.3f}s "
            f"f={float(cand.min_freq):.1f}-{float(cand.max_freq):.1f}Hz "
            f"reason=min_consecutive_chunks_not_satisfied"
        )


def _summary_json_stem_fragment(label: str, *, max_len: int = 56) -> str:
    """Single path component for summary JSON stems (station / channel / etc.)."""
    s = (label or "").strip() or "UNK"
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in s)[:max_len]


def _detection_start_filename_fragment(abs_start: datetime, *, max_len: int = 80) -> str:
    """UTC detection start (matches payload StartTime); compact, path-safe, sub-second capable."""
    dt = abs_start.astimezone(timezone.utc)
    body = dt.strftime("%Y%m%d_%H%M%S")
    if dt.microsecond:
        body += f"_{dt.microsecond:06d}"
    body += "Z"
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in body)[:max_len]


def _json_detection_strictly_overlaps(payload1: dict[str, Any], payload2: dict[str, Any]) -> bool:
    """True when two JSON detection payloads have strict actual time overlap."""
    try:
        t1_start = parse_json_iso_datetime(payload1.get("StartTime"))
        t1_end = parse_json_iso_datetime(payload1.get("EndTime"))
        t2_start = parse_json_iso_datetime(payload2.get("StartTime"))
        t2_end = parse_json_iso_datetime(payload2.get("EndTime"))
        return (t1_start < t2_end) and (t2_start < t1_end)
    except Exception:
        return False


def _staging_has_overlapping_detection(
    output_dir: Path,
    payload: dict[str, Any],
) -> Path | None:
    """Return the first existing staged JSON from the same station/channel with strict time overlap."""
    station = str(payload.get("Station", "") or "")
    channel = str(payload.get("Channel", "") or "")
    for existing_path in sorted(output_dir.glob("*_LOCAL_LEVEL_0_*_GANON*.json")):
        try:
            with open(existing_path, "r", encoding="utf-8") as f:
                existing_payload = json.load(f)
            if str(existing_payload.get("Station", "") or "") != station:
                continue
            if str(existing_payload.get("Channel", "") or "") != channel:
                continue
            if _json_detection_strictly_overlaps(existing_payload, payload):
                return existing_path
        except Exception:
            continue
    return None


def _collapse_near_duplicate_summary_candidates(candidates: list[SummaryCandidate]) -> list[SummaryCandidate]:
    if not candidates:
        return []

    def _time_iou(a: SummaryCandidate, b: SummaryCandidate) -> float:
        a0, a1 = float(a.start_seconds), float(a.end_seconds)
        b0, b1 = float(b.start_seconds), float(b.end_seconds)
        inter = max(0.0, min(a1, b1) - max(a0, b0))
        union = max(a1, b1) - min(a0, b0)
        return inter / union if union > 0.0 else 0.0

    def _freq_iou(a: SummaryCandidate, b: SummaryCandidate) -> float:
        a0, a1 = float(a.min_freq), float(a.max_freq)
        b0, b1 = float(b.min_freq), float(b.max_freq)
        inter = max(0.0, min(a1, b1) - max(a0, b0))
        union = max(a1, b1) - min(a0, b0)
        return inter / union if union > 0.0 else 0.0

    def _primary_family(c: SummaryCandidate) -> tuple[str, float | None]:
        meta = getattr(c, 'harmonic_family_metadata', None)
        best = meta.get('best_family') if isinstance(meta, dict) else None
        if not isinstance(best, dict):
            return ('', None)
        name = str(best.get('signal_name', '') or '')
        spacing = best.get('harmonic_spacing_hz', best.get('f1_hz'))
        try:
            spacing = float(spacing) if spacing is not None else None
        except (TypeError, ValueError):
            spacing = None
        return (name, spacing)

    def _same_family(a: SummaryCandidate, b: SummaryCandidate) -> bool:
        name_a, spacing_a = _primary_family(a)
        name_b, spacing_b = _primary_family(b)
        if name_a != name_b:
            return False
        if spacing_a is None or spacing_b is None:
            return spacing_a is spacing_b
        return abs(float(spacing_a) - float(spacing_b)) <= 2.0

    def _score(c: SummaryCandidate) -> tuple[float, int, float]:
        meta = getattr(c, 'harmonic_family_metadata', None)
        best = meta.get('best_family') if isinstance(meta, dict) else None
        harmonic_count = 0
        if isinstance(best, dict):
            try:
                harmonic_count = int(best.get('harmonic_count', 0) or 0)
            except (TypeError, ValueError):
                harmonic_count = 0
        duration = float(c.end_seconds) - float(c.start_seconds)
        return (float(c.correlation), harmonic_count, duration)

    sorted_cands = sorted(candidates, key=lambda c: (float(c.start_seconds), float(c.end_seconds), float(c.min_freq), float(c.max_freq)))
    kept: list[SummaryCandidate] = []
    for cand in sorted_cands:
        replaced = False
        for idx, prev in enumerate(list(kept)):
            if not _same_family(prev, cand):
                continue
            if _time_iou(prev, cand) < 0.98:
                continue
            if _freq_iou(prev, cand) < 0.98:
                continue
            if _score(cand) > _score(prev):
                print(
                    f"[SUMMARY DEDUPE] replacing near-duplicate summary "
                    f"t={prev.start_seconds:.3f}-{prev.end_seconds:.3f}s with "
                    f"t={cand.start_seconds:.3f}-{cand.end_seconds:.3f}s"
                )
                kept[idx] = cand
            else:
                print(
                    f"[SUMMARY DEDUPE] dropping near-duplicate summary "
                    f"t={cand.start_seconds:.3f}-{cand.end_seconds:.3f}s because it overlaps "
                    f"t={prev.start_seconds:.3f}-{prev.end_seconds:.3f}s"
                )
            replaced = True
            break
        if not replaced:
            kept.append(cand)
    return kept


def _classify_cli_harmonic_family(base_freq: float, harmonic_count: int, detection_config: dict[str, Any]) -> str:
    rules = detection_config.get('harmonic_family_naming_rules', []) if isinstance(detection_config, dict) else []
    if not isinstance(rules, list):
        return 'Unknown'
    try:
        base_freq = float(base_freq)
    except (TypeError, ValueError):
        base_freq = float('nan')
    try:
        harmonic_count = int(harmonic_count)
    except (TypeError, ValueError):
        harmonic_count = 0
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        name = str(rule.get('name', '')).strip() or 'Unknown'
        f1_ranges = rule.get('f1_ranges_hz', None)
        if not isinstance(f1_ranges, list) or not f1_ranges:
            f1_ranges = [[rule.get('f1_min_hz', None), rule.get('f1_max_hz', None)]]
        parsed_ranges: list[tuple[float, float]] = []
        for rng in f1_ranges:
            if not isinstance(rng, (list, tuple)) or len(rng) < 2:
                continue
            try:
                f1_min = float(rng[0]) if rng[0] is not None else float('-inf')
            except (TypeError, ValueError):
                f1_min = float('-inf')
            try:
                f1_max = float(rng[1]) if rng[1] is not None else float('inf')
            except (TypeError, ValueError):
                f1_max = float('inf')
            parsed_ranges.append((f1_min, f1_max))
        try:
            min_harm = int(rule.get('min_harmonics')) if rule.get('min_harmonics') is not None else 0
        except (TypeError, ValueError):
            min_harm = 0
        try:
            max_harm = int(rule.get('max_harmonics')) if rule.get('max_harmonics') is not None else 10**9
        except (TypeError, ValueError):
            max_harm = 10**9
        if np.isfinite(base_freq) and any(lo <= base_freq <= hi for lo, hi in parsed_ranges) and min_harm <= harmonic_count <= max_harm:
            return name
    return 'Unknown'


def _infer_cli_harmonic_metadata(
    member_detections: list[Any],
    local_times: np.ndarray,
    local_freqs: np.ndarray,
    chunk_start_time: float,
    recording_start_time: datetime,
    detection_config: dict[str, Any],
) -> dict[str, Any]:
    lt = np.asarray(local_times, dtype=float)
    lf = np.asarray(local_freqs, dtype=float)
    nt = int(lt.size)
    nf = int(lf.size)
    if nt <= 0 or nf <= 0 or not member_detections:
        return {}

    built_tracks: list[dict[str, Any]] = []
    for det in list(member_detections or []):
        bc0 = max(0, min(int(det.bbox_cols[0]), nt - 1))
        bc1 = max(0, min(int(det.bbox_cols[1]), nt - 1))
        r0 = max(0, min(int(det.bbox_rows[0]), nf - 1))
        r1 = max(0, min(int(det.bbox_rows[1]), nf - 1))
        t0 = float(lt[min(bc0, bc1)]) + float(chunk_start_time)
        t1 = float(lt[max(bc0, bc1)]) + float(chunk_start_time)
        center_f = 0.5 * (float(lf[r0]) + float(lf[r1]))
        built_tracks.append({
            'center_f': float(center_f),
            'box_t0': float(t0),
            'box_t1': float(t1),
        })

    valid_tracks = []
    for tr in built_tracks:
        cf = float(tr.get('center_f', float('nan')))
        t0 = float(tr.get('box_t0', float('nan')))
        t1 = float(tr.get('box_t1', float('nan')))
        if np.isfinite(cf) and cf > 0.0 and np.isfinite(t0) and np.isfinite(t1):
            valid_tracks.append((cf, min(t0, t1), max(t0, t1), tr))
    valid_tracks.sort(key=lambda x: x[0])
    if not valid_tracks:
        return {}

    lowest_detection_hz = float(valid_tracks[0][0])
    best_pair = None
    if len(valid_tracks) >= 2:
        for idx_a in range(len(valid_tracks)):
            cf_a, t0_a, t1_a, _ = valid_tracks[idx_a]
            for idx_b in range(idx_a + 1, len(valid_tracks)):
                cf_b, t0_b, t1_b, _ = valid_tracks[idx_b]
                if min(t1_a, t1_b) - max(t0_a, t0_b) >= 0.0:
                    best_pair = (cf_a, cf_b)
                    break
            if best_pair is not None:
                break

    f1_hz = float('nan')
    if best_pair is not None:
        f1_hz = float(best_pair[1] - best_pair[0])
        if not np.isfinite(f1_hz) or f1_hz <= 0.0:
            f1_hz = float('nan')

    harmonic_ratio_tol = 0.15
    max_harmonic_order = 8
    members = []
    harmonic_count = 0
    for tr in built_tracks:
        cf = float(tr.get('center_f', float('nan')))
        harmonic_num = None
        if np.isfinite(cf) and np.isfinite(f1_hz) and f1_hz > 0.0:
            ratio = cf / f1_hz
            nearest = int(round(ratio))
            if 1 <= nearest <= max_harmonic_order and abs(ratio - float(nearest)) <= harmonic_ratio_tol:
                harmonic_num = nearest
                harmonic_count += 1
        t0 = float(tr.get('box_t0', float('nan')))
        t1 = float(tr.get('box_t1', float('nan')))
        abs_start = recording_start_time + timedelta(seconds=t0)
        abs_end = recording_start_time + timedelta(seconds=t1)
        members.append({
            'center_f_hz': cf,
            'harmonic_num': harmonic_num,
            'box_t0_s': t0,
            'box_t1_s': t1,
            'box_start_utc': abs_start.isoformat(),
            'box_end_utc': abs_end.isoformat(),
        })

    if not np.isfinite(f1_hz) or f1_hz <= 0.0:
        f1_hz = lowest_detection_hz
        harmonic_count = max(harmonic_count, len(valid_tracks))
        if members:
            members[0]['harmonic_num'] = members[0].get('harmonic_num') or 1

    signal_name = _classify_cli_harmonic_family(f1_hz, harmonic_count, detection_config)
    family_t0_s = min(float(m['box_t0_s']) for m in members) if members else None
    family_t1_s = max(float(m['box_t1_s']) for m in members) if members else None
    family_start_utc = min((m['box_start_utc'] for m in members if m.get('box_start_utc')), default=None)
    family_end_utc = max((m['box_end_utc'] for m in members if m.get('box_end_utc')), default=None)
    fam = {
        'family_id': 1,
        'signal_name': signal_name,
        'f1_hz': float(f1_hz),
        'lowest_detection_hz': float(lowest_detection_hz),
        'harmonic_spacing_hz': float(f1_hz),
        'harmonic_count': int(harmonic_count),
        'family_t0_s': family_t0_s,
        'family_t1_s': family_t1_s,
        'family_start_utc': family_start_utc,
        'family_end_utc': family_end_utc,
        'members': members,
    }
    return {'families': [fam], 'best_family': fam}


def write_summary_jsons(
    candidates: list[SummaryCandidate],
    output_dir: Path,
    start_time: datetime,
    max_files: int | None = None,
    *,
    full_recording_span: bool = False,
    recording_duration_seconds: float = 0.0,
    extra_json_fields: dict[str, Any] | None = None,
    filename_stem_prefix: str | None = None,
    drop_duplicate_staging_overlaps: bool = False,
) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    candidates = _collapse_near_duplicate_summary_candidates(list(candidates or []))
    written: list[Path] = []
    for i, cand in enumerate(candidates, start=1):
        if full_recording_span and recording_duration_seconds > 0.0:
            abs_start = start_time
            abs_end = start_time + timedelta(seconds=float(recording_duration_seconds))
        else:
            abs_start = start_time + timedelta(seconds=cand.start_seconds)
            abs_end = start_time + timedelta(seconds=cand.end_seconds)
        cand_features = cand.features if isinstance(cand.features, dict) else {}
        payload = {
            "StartTime": abs_start.isoformat(),
            "EndTime": abs_end.isoformat(),
            "MaxFreq": float(cand.max_freq),
            "MinFreq": float(cand.min_freq),
            "Correlation": float(cand.correlation),
            "Platform": cand.platform,
            "Station": cand.station,
            "Network": cand.network,
            "Channel": cand.channel,
            "Features": features_for_tp_model_and_json(cand_features),
        }
        profile_block = cand_features.get('ProfileFeatures_0_1000_128')
        if isinstance(profile_block, dict):
            payload['ProfileFeatures_0_1000_128'] = profile_block
        if cand.prob_tp is not None:
            payload["ProbTP"] = float(cand.prob_tp)
        if getattr(cand, "prob_tp_stage1", None) is not None:
            payload["ProbTPStage1"] = float(cand.prob_tp_stage1)
        if getattr(cand, "prob_tp_stage2", None) is not None:
            payload["ProbTPStage2"] = float(cand.prob_tp_stage2)
        payload["SummaryRawDetectionCount"] = int(
            getattr(cand, "summary_raw_detection_count", 0) or 0
        )
        fill_pct = getattr(cand, "summary_threshold_fill_percentage", None)
        if fill_pct is not None:
            payload["SummaryThresholdFillPercentage"] = float(fill_pct)
        fill_above_count = getattr(cand, "summary_threshold_above_count", None)
        if fill_above_count is not None:
            payload["SummaryThresholdAboveCount"] = int(fill_above_count)
        fill_total_count = getattr(cand, "summary_threshold_total_cell_count", None)
        if fill_total_count is not None:
            payload["SummaryThresholdTotalCellCount"] = int(fill_total_count)
        individual = getattr(cand, "individual_detections", None)
        if individual:
            payload["IndividualDetections"] = individual
        harmonic_meta = getattr(cand, "harmonic_family_metadata", None)
        if harmonic_meta:
            payload["HarmonicFamilies"] = harmonic_meta.get("families", [])
            best_family = harmonic_meta.get("best_family")
            if isinstance(best_family, dict):
                payload["PrimaryHarmonicFamily"] = best_family
                payload["SignalName"] = str(best_family.get("signal_name", "Unknown") or "Unknown")
        gap_hz = cand.features.get("summary_raw_detection_largest_hz_gap")
        if gap_hz is not None:
            payload["SummaryRawDetectionLargestHzGap"] = float(gap_hz)
        payload["CarBandOverlappingDetectionCount"] = int(
            getattr(cand, "car_band_overlapping_detection_count", 0) or 0
        )
        payload["OutsideSummaryBelowCarFilterFreqMaxHzDetectionCount"] = int(
            getattr(cand, "outside_summary_below_car_filter_freq_max_hz_count", 0) or 0
        )
        outs = getattr(cand, "outside_summary_detections", None)
        if outs:
            payload["OutsideSummaryDetections"] = outs
        if extra_json_fields:
            for k, v in extra_json_fields.items():
                payload[k] = v
        label_suffix = human_label_tp_fp(payload.get("HumanLabel"))
        suffix = f"_{label_suffix}" if label_suffix is not None else ""

        # Create filename in format: {STATION}_LOCAL_LEVEL_0_{CHANNEL}-{TIMESTAMP}_GANON.json
        station = cand.station if cand.station else "unknown_station"
        channel = cand.channel if cand.channel else "UNK"

        # Format timestamp as YYYYMMDDHHMMSSmilliseconds (no separators)
        dt = abs_start.astimezone(timezone.utc)
        timestamp = dt.strftime("%Y%m%d%H%M%S")
        # Add milliseconds (3 digits)
        milliseconds = dt.microsecond // 1000
        timestamp += f"{milliseconds:03d}"

        signal_name_for_file = str(payload.get("SignalName", "") or "").strip()
        file_signal_token = ''.join(
            ch if ch.isalnum() or ch in ('-', '_') else '_' for ch in signal_name_for_file
        ).strip('_') or 'Unknown'

        path = output_dir / f"{station}_LOCAL_LEVEL_0_{channel}-{timestamp}_GANON_{file_signal_token}{suffix}.json"
        png_path = path.with_suffix('.png')
        if drop_duplicate_staging_overlaps:
            duplicate_path = _staging_has_overlapping_detection(output_dir, payload)
            if duplicate_path is not None:
                print(
                    f"[SUMMARY REJECT WRITE] {path.name} reason=duplicate_staging_overlap existing={duplicate_path.name}"
                )
                print(
                    f"[STAGING DUPLICATE SKIP] {path.name} overlaps existing {duplicate_path.name}; not writing new staged JSON"
                )
                continue
        render_info = getattr(cand, "spectrogram_render", None)
        if isinstance(render_info, dict):
            try:
                save_detection_spectrogram_png(
                    output_path=png_path,
                    spectrogram_db=np.asarray(render_info["spectrogram_db"]),
                    freqs=np.asarray(render_info["freqs"]),
                    times_sec=np.asarray(render_info["times_sec"]),
                    detection_start_sec=float(render_info["detection_start_sec"]),
                    detection_end_sec=float(render_info["detection_end_sec"]),
                    min_freq_hz=float(render_info["min_freq_hz"]),
                    max_freq_hz=float(render_info["max_freq_hz"]),
                    recording_start_utc=render_info["recording_start_utc"],
                    title=str(render_info.get("title", "") or ""),
                    annotation_lines=list(render_info.get("annotation_lines", []) or []),
                    harmonic_line_freqs_hz=list(render_info.get("harmonic_line_freqs_hz", []) or []),
                    harmonic_line_label=render_info.get("harmonic_line_label"),
                    correlation_matrix=render_info.get("correlation_matrix"),
                    individual_detections=list(render_info.get("individual_detections", []) or []),
                )
                payload["SpectrogramPath"] = str(png_path.resolve())
            except Exception as exc:
                print(f"[WARN] Failed to render spectrogram PNG for {path.name}: {exc}")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        written.append(path)
        if max_files is not None and len(written) >= max_files:
            break
    return written


def _format_review_bounds(bounds: Any) -> str:
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
        return ''
    lo, hi = bounds[0], bounds[1]
    if lo is not None and hi is not None:
        return f'[{lo}, {hi}]'
    if lo is not None:
        return f'>= {lo}'
    if hi is not None:
        return f'<= {hi}'
    return ''


def _build_render_annotation_lines(*, start_time_utc: datetime, correlation: float, features: dict[str, Any], detection_config: dict[str, Any], prob_tp_stage1: float | None, prob_tp_stage2: float | None, primary_harmonic_family: dict[str, Any] | None = None) -> list[str]:
    lines = [f'StartTime: {start_time_utc.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]} UTC']
    review = detection_config.get('analyst_review_filters', {}) if isinstance(detection_config, dict) else {}
    rules = review.get('rules', []) if isinstance(review, dict) else []
    seen: set[str] = set()
    for rule in rules if isinstance(rules, list) else []:
        summary_fields = rule.get('summary_fields', {}) or {}
        if isinstance(summary_fields, dict):
            for key, bounds in summary_fields.items():
                if key in seen:
                    continue
                val = correlation if key == 'Correlation' else None
                req = _format_review_bounds(bounds)
                val_txt = 'NA' if val is None else f'{float(val):.6g}'
                lines.append(f'{key}: {val_txt}' + (f' (req {req})' if req else ''))
                seen.add(key)
        feature_fields = rule.get('feature_fields', {}) or {}
        if isinstance(feature_fields, dict):
            for key, bounds in feature_fields.items():
                if key in seen:
                    continue
                raw = features.get(key) if isinstance(features, dict) else None
                val_txt = 'NA' if raw is None else f'{float(raw):.6g}'
                req = _format_review_bounds(bounds)
                lines.append(f'{key}: {val_txt}' + (f' (req {req})' if req else ''))
                seen.add(key)
    spacing = None
    if isinstance(primary_harmonic_family, dict):
        raw_spacing = primary_harmonic_family.get('harmonic_spacing_hz')
        if raw_spacing is None:
            raw_spacing = primary_harmonic_family.get('f1_hz')
        try:
            spacing = float(raw_spacing) if raw_spacing is not None else None
        except (TypeError, ValueError):
            spacing = None
    if spacing is not None and np.isfinite(spacing):
        lines.append(f'Harmonic Spacing: {spacing:.3f} Hz')
    lines.append(f'Prob Stage 1: {"NA" if prob_tp_stage1 is None else f"{float(prob_tp_stage1):.6g}"}')
    lines.append(f'Prob Stage 2: {"NA" if prob_tp_stage2 is None else f"{float(prob_tp_stage2):.6g}"}')
    return lines


def save_detection_spectrogram_png(
    *,
    output_path: Path,
    spectrogram_db: np.ndarray,
    freqs: np.ndarray,
    times_sec: np.ndarray,
    detection_start_sec: float,
    detection_end_sec: float,
    min_freq_hz: float,
    max_freq_hz: float,
    recording_start_utc: datetime,
    title: str = "",
    annotation_lines: list[str] | None = None,
    harmonic_line_freqs_hz: list[float] | None = None,
    harmonic_line_label: str | None = None,
    correlation_matrix: np.ndarray | None = None,
    individual_detections: list[dict[str, Any]] | None = None,
) -> None:
    spec = np.asarray(spectrogram_db, dtype=float)
    f = np.asarray(freqs, dtype=float)
    t = np.asarray(times_sec, dtype=float)
    if spec.ndim != 2 or f.size == 0 or t.size == 0:
        raise ValueError("invalid spectrogram arrays for PNG render")
    if spec.shape != (f.size, t.size):
        raise ValueError(f"spectrogram shape {spec.shape} does not match freqs/times {(f.size, t.size)}")
    finite = spec[np.isfinite(spec)]
    if finite.size == 0:
        raise ValueError("spectrogram contains no finite values")
    p20 = float(np.percentile(finite, 20.0))
    finite_filt = finite[finite >= p20]
    if finite_filt.size == 0:
        finite_filt = finite
    hist_values, bin_edges = np.histogram(finite_filt, bins=256)
    peak_bin_idx = int(np.argmax(hist_values)) if hist_values.size else 0
    if bin_edges.size >= 2 and peak_bin_idx + 1 < bin_edges.size:
        peak_value = 0.5 * float(bin_edges[peak_bin_idx] + bin_edges[peak_bin_idx + 1])
    else:
        peak_value = p20
    vmin = max(p20, peak_value)
    vmax = float(np.percentile(finite_filt, 99.5))
    if vmax <= vmin:
        vmax = vmin + 1.0
    t0 = float(np.min(t))
    t1 = float(np.max(t))
    if t1 <= t0:
        t1 = t0 + 1.0
    x0_dt = recording_start_utc + timedelta(seconds=t0)
    x1_dt = recording_start_utc + timedelta(seconds=t1)
    x_start_dt = recording_start_utc + timedelta(seconds=float(detection_start_sec))
    x_end_dt = recording_start_utc + timedelta(seconds=float(detection_end_sec))
    x0 = mdates.date2num(x0_dt)
    x1 = mdates.date2num(x1_dt)
    x_start = mdates.date2num(x_start_dt)
    x_end = mdates.date2num(x_end_dt)
    f0 = float(np.min(f))
    f1 = float(np.max(f))
    if f1 <= f0:
        f1 = f0 + 1.0
    output_path.parent.mkdir(parents=True, exist_ok=True)
    corr = None if correlation_matrix is None else np.asarray(correlation_matrix, dtype=float)
    show_corr = bool(corr is not None and corr.ndim == 2 and corr.shape == spec.shape)
    if show_corr:
        fig = plt.figure(figsize=(14, 10), constrained_layout=True, facecolor="black")
        gs = fig.add_gridspec(1, 3, width_ratios=[5, 5, 1.2])
        ax = fig.add_subplot(gs[0, 0])
        ax_corr = fig.add_subplot(gs[0, 1])
        ax_hist = fig.add_subplot(gs[0, 2])
        ax_corr.set_facecolor("black")
    else:
        fig = plt.figure(figsize=(8, 10), constrained_layout=True, facecolor="black")
        gs = fig.add_gridspec(1, 2, width_ratios=[5, 1.2])
        ax = fig.add_subplot(gs[0, 0])
        ax_corr = None
        ax_hist = fig.add_subplot(gs[0, 1])
    ax.set_facecolor("black")
    ax_hist.set_facecolor("black")

    ax.imshow(spec, origin="lower", aspect="auto", extent=[x0, x1, f0, f1], cmap="inferno", vmin=vmin, vmax=vmax)
    rect = Rectangle((x_start, float(min_freq_hz)), max(1e-12, x_end - x_start), max(1e-9, float(max_freq_hz) - float(min_freq_hz)), fill=False, edgecolor="white", linewidth=2.0)
    ax.add_patch(rect)
    if harmonic_line_freqs_hz:
        line_color = '#00ffff'
        x_line0 = x_start
        x_line1 = x_end
        if x_line1 <= x_line0:
            x_line1 = x_line0 + max(1e-12, 0.15 * (x1 - x0))
        x_label = x_line0 + 0.01 * max(1e-12, (x_line1 - x_line0))
        for freq_hz in harmonic_line_freqs_hz:
            try:
                y = float(freq_hz)
            except (TypeError, ValueError):
                continue
            if not np.isfinite(y) or y < f0 or y > f1:
                continue
            ax.plot([x_line0, x_line1], [y, y], color=line_color, linestyle='--', linewidth=1.4, alpha=0.95, zorder=20)
        if harmonic_line_label:
            label_text = str(harmonic_line_label)
            spacing_value = None
            if annotation_lines:
                for line in annotation_lines:
                    if isinstance(line, str) and line.startswith('Harmonic Spacing:'):
                        spacing_value = line.split(':', 1)[1].strip()
                        break
            if spacing_value:
                label_text = f'{label_text} ({spacing_value})'
            label_y = float(min_freq_hz) - 0.02 * max(1e-9, (f1 - f0))
            if label_y < f0:
                label_y = float(min_freq_hz) + 0.02 * max(1e-9, (f1 - f0))
            label_x = x_line0
            ax.text(
                label_x,
                label_y,
                f' {label_text}',
                color=line_color,
                fontsize=8,
                ha='left',
                va='top',
                bbox={"facecolor": "black", "edgecolor": line_color, "alpha": 0.55, "boxstyle": "round,pad=0.2"},
                zorder=21,
            )
    if show_corr and ax_corr is not None:
        corr_finite = corr[np.isfinite(corr)]
        if corr_finite.size:
            corr_vmin = float(np.min(corr_finite))
            corr_vmax = float(np.max(corr_finite))
            if corr_vmax <= corr_vmin:
                corr_vmax = corr_vmin + 1.0
        else:
            corr_vmin, corr_vmax = 0.0, 1.0
        jet_black = matplotlib.colors.LinearSegmentedColormap.from_list(
            'jet_black',
            [
                (0.0, '#000000'),
                (0.12, '#00007f'),
                (0.35, '#0000ff'),
                (0.5, '#00ffff'),
                (0.65, '#ffff00'),
                (0.82, '#ff7f00'),
                (1.0, '#ff0000'),
            ],
        )
        ax_corr.imshow(corr, origin='lower', aspect='auto', extent=[x0, x1, f0, f1], cmap='hsv', vmin=corr_vmin, vmax=corr_vmax)
        corr_rect = Rectangle((x_start, float(min_freq_hz)), max(1e-12, x_end - x_start), max(1e-9, float(max_freq_hz) - float(min_freq_hz)), fill=False, edgecolor='white', linewidth=2.0)
        ax_corr.add_patch(corr_rect)
        if harmonic_line_freqs_hz:
            for freq_hz in harmonic_line_freqs_hz:
                try:
                    y = float(freq_hz)
                except (TypeError, ValueError):
                    continue
                if not np.isfinite(y) or y < f0 or y > f1:
                    continue
                ax_corr.plot([x_start, x_end], [y, y], color='#ffffff', linestyle='--', linewidth=1.4, alpha=0.95, zorder=20)
        for det in (individual_detections or []):
            try:
                dt0 = parse_json_iso_datetime(det.get('start_time'))
                dt1 = parse_json_iso_datetime(det.get('end_time'))
                y0 = float(det.get('min_freq'))
                y1 = float(det.get('max_freq'))
            except Exception:
                continue
            xx0 = mdates.date2num(dt0.astimezone(timezone.utc))
            xx1 = mdates.date2num(dt1.astimezone(timezone.utc))
            yy0 = min(y0, y1)
            yy1 = max(y0, y1)
            ax_corr.add_patch(Rectangle((xx0, yy0), max(1e-12, xx1 - xx0), max(1e-9, yy1 - yy0), fill=False, edgecolor='#ffffff', linewidth=1.0, linestyle='-'))
        ax_corr.set_xlabel('UTC Time', color='white')
        ax_corr.xaxis_date()
        ax_corr.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m-%d\n%H:%M:%S', tz=timezone.utc))
        ax_corr.set_ylabel('Frequency (Hz)', color='white')
        ax_corr.tick_params(axis='x', colors='white')
        ax_corr.tick_params(axis='y', colors='white')
        for spine in ax_corr.spines.values():
            spine.set_color('white')
        ax_corr.set_title('Correlation', color='white')

    ax.set_xlabel("UTC Time", color="white")
    ax.xaxis_date()
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m-%d\n%H:%M:%S', tz=timezone.utc))
    ax.set_ylabel("Frequency (Hz)", color="white")
    ax.tick_params(axis="x", colors="white")
    ax.tick_params(axis="y", colors="white")
    for spine in ax.spines.values():
        spine.set_color("white")
    ax.set_title(output_path.stem, color="white")
    if annotation_lines:
        ax.text(
            0.005,
            0.995,
            "\n".join(str(x) for x in annotation_lines),
            transform=ax.transAxes,
            ha="left",
            va="top",
            color="white",
            fontsize=8,
            bbox={"facecolor": "black", "edgecolor": "white", "alpha": 0.55, "boxstyle": "round,pad=0.35"},
        )

    hist_n, hist_bins, hist_patches = ax_hist.hist(finite, bins=256, orientation='horizontal')
    hist_max = float(np.max(hist_n)) if hist_n.size else 1.0
    norm = matplotlib.colors.Normalize(vmin=float(np.min(finite)), vmax=float(np.max(finite)))
    cmap = plt.cm.inferno
    for bin_idx, patch in enumerate(hist_patches):
        if bin_idx + 1 >= len(hist_bins):
            continue
        color_value = 0.5 * float(hist_bins[bin_idx] + hist_bins[bin_idx + 1])
        patch.set_facecolor(cmap(norm(color_value)))
        patch.set_edgecolor('none')
    color_scale_box = Rectangle((0.0, vmin), hist_max, max(1e-9, vmax - vmin), edgecolor='white', facecolor='white', alpha=0.18, linewidth=1.5)
    ax_hist.add_patch(color_scale_box)
    ax_hist.axhline(peak_value, color='cyan', linestyle='--', linewidth=1.25)
    ax_hist.text(hist_max, vmin, f' vmin={vmin:.1f}', color='white', ha='right', va='bottom', fontsize=8)
    ax_hist.text(hist_max, vmax, f' vmax={vmax:.1f}', color='white', ha='right', va='top', fontsize=8)
    ax_hist.set_xlabel('')
    ax_hist.set_ylabel('')
    ax_hist.set_xticks([])
    ax_hist.tick_params(axis='y', colors='white')
    for side, spine in ax_hist.spines.items():
        spine.set_color('white')
    ax_hist.spines['top'].set_visible(False)
    ax_hist.spines['right'].set_visible(False)
    ax_hist.spines['bottom'].set_visible(False)

    fig.savefig(output_path, dpi=150, facecolor=fig.get_facecolor(), edgecolor='none')
    plt.close(fig)


def _summary_render_info(*, spectrogram_db: np.ndarray, freqs: np.ndarray, times_sec: np.ndarray, detection_start_sec: float, detection_end_sec: float, min_freq_hz: float, max_freq_hz: float, station: str, channel: str, recording_start_utc: datetime, annotation_lines: list[str] | None = None, harmonic_line_freqs_hz: list[float] | None = None, harmonic_line_label: str | None = None, correlation_matrix: np.ndarray | None = None, individual_detections: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "spectrogram_db": np.asarray(spectrogram_db),
        "freqs": np.asarray(freqs),
        "times_sec": np.asarray(times_sec),
        "detection_start_sec": float(detection_start_sec),
        "detection_end_sec": float(detection_end_sec),
        "min_freq_hz": float(min_freq_hz),
        "max_freq_hz": float(max_freq_hz),
        "title": f"{station} {channel}  {min_freq_hz:.1f}-{max_freq_hz:.1f}Hz",
        "recording_start_utc": recording_start_utc,
        "annotation_lines": list(annotation_lines or []),
        "harmonic_line_freqs_hz": [float(x) for x in (harmonic_line_freqs_hz or []) if np.isfinite(float(x))],
        "harmonic_line_label": str(harmonic_line_label) if harmonic_line_label else None,
        "correlation_matrix": None if correlation_matrix is None else np.asarray(correlation_matrix),
        "individual_detections": list(individual_detections or []),
    }


configure_detection_mode_helpers(
    parse_harmonic_spec=parse_harmonic_spec,
    valid_chunk_indices=valid_chunk_indices,
    choose_workers=choose_workers,
    _try_summary_candidate_from_chunk_result=_try_summary_candidate_from_chunk_result,
    load_wav_data_with_meta=load_wav_data_with_meta,
    _log_waveform_stats=_log_waveform_stats,
    _log_response_matrix_stats=_log_response_matrix_stats,
    _log_chunk_identity=_log_chunk_identity,
    filter_detections_for_chunk=filter_detections_for_chunk,
    summary_candidate_passes_max_correlation_threshold=summary_candidate_passes_max_correlation_threshold,
    summary_candidate_passes_filters=summary_candidate_passes_filters,
    largest_bbox_freq_gap_between_detections_hz=largest_bbox_freq_gap_between_detections_hz,
    _summary_hz_gap_allowed_by_config=_summary_hz_gap_allowed_by_config,
    compute_summary_features_from_arrays=compute_summary_features_from_arrays,
    _features_with_summary_raw_detection_largest_hz_gap=_features_with_summary_raw_detection_largest_hz_gap,
    _infer_cli_harmonic_metadata=_infer_cli_harmonic_metadata,
    _summary_render_info=_summary_render_info,
    collect_summary_member_detection_json_records=collect_summary_member_detection_json_records,
    summary_candidate_passes_feature_filters=summary_candidate_passes_feature_filters,
    tp_model_evaluate_summary=tp_model_evaluate_summary,
    _build_render_annotation_lines=_build_render_annotation_lines,
    build_summary_candidate_with_car_and_outside=build_summary_candidate_with_car_and_outside,
    parse_standard_wav_filename=parse_standard_wav_filename,
    probe_wav_directory_for_context=probe_wav_directory_for_context,
)

def _exception_is_data_read_failure(exc: BaseException) -> bool:
    msg = str(exc or '').lower()
    patterns = (
        'failed to load ndc data',
        'failed to load wav file',
        'with --ndc, required:',
        'with --iei, required:',
        'with --qst, required:',
        'iei http 404',
    )
    return any(p in msg for p in patterns)


def _write_failure_log(args: argparse.Namespace, exc: BaseException) -> Path | None:
    if _exception_is_data_read_failure(exc):
        return None
    try:
        log_dir = Path.cwd() / 'logs'
        log_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        station = str(getattr(args, 'ndc_station', '') or getattr(args, 'iei_station', '') or '').strip() or 'unknownstation'
        channel = str(getattr(args, 'ndc_channel', '') or getattr(args, 'iei_channel', '') or '').strip() or 'unknownchannel'
        start_time_raw = str(
            getattr(args, 'ndc_start_time', '')
            or getattr(args, 'iei_start_utc', '')
            or getattr(args, 'qst_start_utc', '')
            or ''
        ).strip()
        start_token = ''.join(ch if ch.isalnum() else '_' for ch in start_time_raw).strip('_') or 'unknownstart'
        base = f'ganon_cli_failure_{station}_{channel}_{start_token}_{ts}'
        path = log_dir / f'{base}.log'
        lines = [
            f'timestamp_utc: {datetime.now(timezone.utc).isoformat()}',
            f"argv: {' '.join(sys.argv)}",
            f'cwd: {Path.cwd()}',
            f'error_type: {type(exc).__name__}',
            f'error: {exc}',
            '',
            'traceback:',
            traceback.format_exc(),
        ]
        path.write_text('\n'.join(lines))
        return path
    except Exception:
        return None

# -----------------------------
# Main
# -----------------------------

def run_cli(args: argparse.Namespace) -> int:
    if getattr(args, "labeled_json_dir", None):
        return run_labeled_json_dir_cli(args, {
            "load_json": load_json,
            "human_label_tp_fp": human_label_tp_fp,
            "parse_json_iso_datetime": parse_json_iso_datetime,
            "format_qst_utc_z": format_qst_utc_z,
            "resolve_qst_source_id": resolve_qst_source_id,
            "fetch_qst_audio_core": fetch_qst_audio_core,
            "load_runtime_context": load_runtime_context,
            "run_labeled_json_chunk_spectrogram_export": run_labeled_json_chunk_spectrogram_export,
            "run_detection_pipeline": run_detection_pipeline,
            "write_summary_jsons": write_summary_jsons,
        })
    if getattr(args, "qst_chunk_pipeline", False):
        return run_qst_chunk_pipeline_cli(args, {
            "load_json": load_json,
            "load_main_config": load_main_config,
            "load_template_bank": __import__("template_bank_io", fromlist=["load_template_bank"]).load_template_bank,
            "read_qst_chunk_map_windows": read_qst_chunk_map_windows,
            "iter_qst_pipeline_windows": iter_qst_pipeline_windows,
            "parse_qst_iso_utc": parse_qst_iso_utc,
            "format_qst_utc_z": format_qst_utc_z,
            "resolve_qst_source_id": resolve_qst_source_id,
            "fetch_qst_audio_core": fetch_qst_audio_core,
            "load_runtime_context": load_runtime_context,
            "run_detection_pipeline": run_detection_pipeline,
            "build_standard_wav_filename_for_save": build_standard_wav_filename_for_save,
            "save_combined_wav": save_combined_wav,
            "write_summary_jsons": write_summary_jsons,
            "_tp_cascade_set_last": _tp_cascade_set_last,
            "_tp_cascade_get_last": _tp_cascade_get_last,
            "_parse_last_tp_cascade_fields": _parse_last_tp_cascade_fields,
            "_tp_eval_reason_from_text": _tp_eval_reason_from_text,
            "_tp_model_stage_config": _tp_model_stage_config,
            "_summary_json_stem_fragment": _summary_json_stem_fragment,
            "_tp_cascade_thresholds_text": _tp_cascade_thresholds_text,
        })

    total_start = time.perf_counter()
    ctx, timings = load_runtime_context(
        args,
        EPOCH=EPOCH,
        RuntimeContext=RuntimeContext,
        load_main_config=load_main_config,
        load_json=load_json,
        compute_time_roi_seconds=compute_time_roi_seconds,
        probe_wav_directory_for_context=probe_wav_directory_for_context,
        fetch_qst_audio_to_signal=fetch_qst_audio_to_signal,
        fetch_iei_audio_to_signal=fetch_iei_audio_to_signal,
        load_ndc_signal=load_ndc_signal,
        parse_standard_wav_filename=parse_standard_wav_filename,
    )
    candidates = run_detection_pipeline(ctx, args, timings)
    stop_one = bool(ctx.detection_config.get("stop_after_first_summary_json", False))

    hl_cli = getattr(args, "qst_human_label", None) if bool(getattr(args, "qst", False)) else None
    extra_fields: dict[str, Any] | None = {"HumanLabel": hl_cli} if hl_cli else None
    # Get station for logging
    station = str(getattr(args, "ndc_station", "") or getattr(args, "iei_station", "") or getattr(args, "qst_filename_network", "") or "").strip() or "UNK"

    print(f"[SUMMARY OUTPUT {station}] candidates_before_write={len(candidates)}")
    written = write_summary_jsons(
        candidates=candidates,
        output_dir=Path(args.output_dir),
        start_time=ctx.start_time,
        max_files=1 if stop_one else None,
        full_recording_span=stop_one,
        recording_duration_seconds=float(ctx.duration_seconds),
        extra_json_fields=extra_fields,
        drop_duplicate_staging_overlaps=bool(ctx.detection_config.get("drop_duplicate_staging_overlaps", False)),
    )
    print(f"[SUMMARY OUTPUT {station}] jsons_written={len(written)}")
    if candidates and not written:
        print("[SUMMARY OUTPUT] candidates existed but zero JSONs were written")

    print(f"[TIMING] initialize: {timings.get('initialize', 0.0):.3f} s")
    print(f"[TIMING] read_configs: {timings.get('read_configs', 0.0):.3f} s")
    print(f"[TIMING] read_wav: {timings.get('read_wav', 0.0):.3f} s")
    print(f"[TIMING] create_initial_spectrogram: {timings.get('create_initial_spectrogram', 0.0):.3f} s")
    print(f"[TIMING] read_templates: {timings.get('read_templates', 0.0):.3f} s")
    print(f"[TIMING] run_templates: {timings.get('run_templates', 0.0):.3f} s")
    print(f"[TIMING] create_correlation_matrix: {timings.get('create_correlation_matrix', 0.0):.3f} s")
    print(f"[TIMING] run_detector_over_correlation_matrix: {timings.get('run_detector_over_correlation_matrix', 0.0):.3f} s")
    print(f"[TIMING] total_runtime: {time.perf_counter() - total_start:.3f} s")
    print(f"Wrote {len(written)} detection JSON file(s) to {Path(args.output_dir).resolve()}")

    # Print summary rejection statistics
    ctx.rejection_stats.print_summary(station)

    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli(parse_args()))
