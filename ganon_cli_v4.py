#!/usr/bin/env python3
# Lineage: GANON v6 detection science (developer drop ganon_cli_v6.py) with our
# speed/deployment layer re-applied (float32 correlation, warm GanonDetector,
# basename model-path fallback, vectorized masks, chunk-skip guard). Filename and
# GanonDetector API are kept stable for the Azure validator. See Changes.md.
from __future__ import annotations

import argparse
import ast
import copy
import csv
import gc
import io
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
from scipy.io import wavfile
from scipy.signal import butter, decimate, filtfilt, hilbert, spectrogram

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
    platform: str = "drone"
    prob_tp: float | None = None
    prob_tp_stage1: float | None = None
    prob_tp_stage2: float | None = None
    summary_raw_detection_count: int = 0
    outside_summary_detections: list[dict[str, Any]] | None = None
    car_band_overlapping_detection_count: int = 0
    outside_summary_below_car_filter_freq_max_hz_count: int = 0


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
    template_chunking_cfg: dict[str, Any]
    detection_config: dict[str, Any]
    template_bank: dict[str, np.ndarray]
    roi_seconds: tuple[float, float] | None
    source_kind: str
    source_wav: str | None
    source_wav_dir: str | None
    detection_config_path: Path | None = None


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
    src.add_argument(
        "--wav-dir",
        help="Directory of *.wav chunk files (timestamped names; see Examples in --help)",
    )
    src.add_argument(
        "--qst",
        action="store_true",
        help="Fetch WAV from QST API (requires --qst-source-id, station, channel, start/end UTC)",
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

    n_src = sum(
        [
            bool(args.wav and str(args.wav).strip()),
            bool(args.wav_dir and str(args.wav_dir).strip()),
            bool(args.qst) and not bool(labeled_dir),
            bool(labeled_dir),
        ]
    )
    if n_src == 0:
        parser.error("Specify exactly one of: --wav, --wav-dir, --qst, --labeled-json-dir")
    if n_src > 1:
        parser.error("Use only one of: --wav, --wav-dir, --qst, --labeled-json-dir")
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

def compute_spectrogram(
    signal: np.ndarray,
    sample_rate: float,
    decimation_factor: int,
    window_seconds: float,
    overlap_percent: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    if decimation_factor < 1:
        raise ValueError("Decimation factor must be >= 1")
    if window_seconds <= 0:
        raise ValueError("Window length must be > 0 seconds")
    if not (0.0 <= overlap_percent < 100.0):
        raise ValueError("Overlap percent must be in [0, 100)")
    if decimation_factor > 1:
        proc_signal = decimate(signal, decimation_factor, ftype="fir", zero_phase=True)
        proc_fs = sample_rate / decimation_factor
    else:
        # No decimation: scipy.signal.spectrogram never mutates its input, so a
        # copy here just clones the (large, zero-padded) chunk buffer for nothing.
        proc_signal = signal
        proc_fs = sample_rate
    if proc_signal.size < 8:
        raise ValueError("Signal is too short after decimation")
    nperseg = max(8, int(round(window_seconds * proc_fs)))
    nperseg = min(nperseg, proc_signal.size)
    if nperseg < 8:
        raise ValueError("Window is too short for a stable spectrogram")
    noverlap = int(round(nperseg * overlap_percent / 100.0))
    noverlap = min(noverlap, nperseg - 1)
    freqs, times, sxx = spectrogram(
        proc_signal,
        fs=proc_fs,
        window="hann",
        nperseg=nperseg,
        noverlap=noverlap,
        nfft=nperseg,
        detrend=False,
        scaling="density",
        mode="psd",
    )
    sxx = np.maximum(sxx, np.finfo(float).tiny)
    raw_sxx_db = 10.0 * np.log10(sxx)
    return freqs, times, raw_sxx_db, proc_fs


def find_long_zero_ranges(signal: np.ndarray, min_gap_samples: int) -> list[tuple[int, int]]:
    if min_gap_samples <= 0 or signal.size == 0:
        return []
    # Vectorized run-length: bracket the zero mask with False so leading/trailing
    # zero runs are captured, then read off rising (+1) and falling (-1) edges.
    # ends are exclusive, matching the original loop's (gap_start, i) semantics.
    zero_mask = np.asarray(signal == 0).astype(np.int8)
    edges = np.diff(np.concatenate(([0], zero_mask, [0])))
    starts = np.flatnonzero(edges == 1)
    ends = np.flatnonzero(edges == -1)
    keep = (ends - starts) >= min_gap_samples
    return list(zip(starts[keep].tolist(), ends[keep].tolist()))


def build_valid_col_mask(
    times: np.ndarray,
    real_col_mask: np.ndarray,
    real_signal_chunk: np.ndarray,
    sample_rate: float,
    pad_seconds: float,
    gap_seconds_threshold: float,
) -> np.ndarray:
    valid_col_mask = np.zeros(len(times), dtype=bool)
    if real_col_mask is None or not np.any(real_col_mask):
        return valid_col_mask

    valid_col_mask[real_col_mask] = True
    gap_samples_threshold = int(round(max(0.0, gap_seconds_threshold) * sample_rate))
    long_gap_ranges = find_long_zero_ranges(real_signal_chunk, gap_samples_threshold)
    if not long_gap_ranges:
        return valid_col_mask

    real_times = times[real_col_mask] - float(pad_seconds)
    real_col_indices = np.flatnonzero(real_col_mask)
    sample_idx = np.round(real_times * sample_rate).astype(np.int64)

    invalid = (sample_idx < 0) | (sample_idx >= len(real_signal_chunk))

    # In-gap test without the per-column loop: gaps from find_long_zero_ranges are
    # sorted and non-overlapping, so the only gap that can contain sample_idx is the
    # last one whose start <= sample_idx (searchsorted), then check its end.
    g0s = np.fromiter((g[0] for g in long_gap_ranges), dtype=np.int64, count=len(long_gap_ranges))
    g1s = np.fromiter((g[1] for g in long_gap_ranges), dtype=np.int64, count=len(long_gap_ranges))
    pos = np.searchsorted(g0s, sample_idx, side="right") - 1
    has_cand = pos >= 0
    cand = np.clip(pos, 0, len(g0s) - 1)
    in_gap = has_cand & (sample_idx >= g0s[cand]) & (sample_idx < g1s[cand])

    valid_col_mask[real_col_indices[invalid | in_gap]] = False
    return valid_col_mask


def apply_whitening_with_valid_mask(
    image: np.ndarray,
    valid_col_mask: np.ndarray,
    vertical: bool = False,
    horizontal: bool = False,
) -> np.ndarray:
    display = image.copy()
    if valid_col_mask is None or not np.any(valid_col_mask):
        return display
    if horizontal:
        for i in range(display.shape[0]):
            background = np.median(display[i, valid_col_mask])
            display[i, valid_col_mask] = display[i, valid_col_mask] - background
    if vertical:
        for j in np.where(valid_col_mask)[0]:
            background = np.median(display[:, j])
            display[:, j] = display[:, j] - background
    return display


def compute_search_spectrogram_for_signal(
    signal: np.ndarray,
    sample_rate: float,
    decimation_factor: int,
    window_seconds: float,
    overlap_percent: float,
    vertical_whiten: bool,
    horizontal_whiten: bool,
    pad_enabled: bool,
    pad_seconds: float,
    gap_whitening_min_seconds: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, float]:
    if pad_enabled and pad_seconds > 0.0:
        pad_samples = int(round(pad_seconds * sample_rate))
        signal_for_spec = np.pad(signal, (pad_samples, pad_samples), mode="constant")
        real_start_s = pad_seconds
    else:
        signal_for_spec = signal
        real_start_s = 0.0

    freqs, times, raw_sxx_db, proc_fs = compute_spectrogram(
        signal=signal_for_spec,
        sample_rate=sample_rate,
        decimation_factor=decimation_factor,
        window_seconds=window_seconds,
        overlap_percent=overlap_percent,
    )

    real_duration_s = len(signal) / float(sample_rate)
    real_end_s = real_start_s + real_duration_s
    real_col_mask = (times >= real_start_s) & (times <= real_end_s)
    if not np.any(real_col_mask):
        raise RuntimeError("No real data columns found in spectrogram")

    valid_col_mask = build_valid_col_mask(
        times=times,
        real_col_mask=real_col_mask,
        real_signal_chunk=np.asarray(signal),
        sample_rate=sample_rate,
        pad_seconds=real_start_s,
        gap_seconds_threshold=gap_whitening_min_seconds,
    )

    display = apply_whitening_with_valid_mask(
        raw_sxx_db,
        valid_col_mask=valid_col_mask,
        vertical=vertical_whiten,
        horizontal=horizontal_whiten,
    )

    cropped_display = display[:, real_col_mask]
    cropped_raw = raw_sxx_db[:, real_col_mask]
    cropped_times = times[real_col_mask] - real_start_s
    return freqs, cropped_times, cropped_display, cropped_raw, proc_fs


def slice_time_roi(
    image: np.ndarray,
    times_axis: np.ndarray,
    roi_seconds: tuple[float, float] | None,
) -> tuple[np.ndarray, np.ndarray, int, int]:
    if roi_seconds is None:
        return image, times_axis, 0, image.shape[1]
    roi_start, roi_end = roi_seconds
    time_mask = (times_axis >= roi_start) & (times_axis <= roi_end)
    if not np.any(time_mask):
        raise RuntimeError("ROI does not overlap the spectrogram time axis")
    col_idx = np.where(time_mask)[0]
    c0, c1 = int(col_idx[0]), int(col_idx[-1]) + 1
    return image[:, c0:c1], times_axis[c0:c1], c0, c1


def save_spectrogram_npz(path: str | None, image: np.ndarray, freqs: np.ndarray, times_axis: np.ndarray, start_time: datetime) -> None:
    if not path:
        return
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(out, image=image, freqs=freqs, times=times_axis, start_time=start_time.isoformat())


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
    {"max_correlation", "mean_correlation", "correlation_std"}
)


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
    # Fall back to local copies. Note pathlib discards the base when the rhs is
    # absolute (`Path("/repo") / "/home/kgoddard/x"` -> "/home/kgoddard/x"), so a
    # cascade config that hardcodes an absolute path from the dev's machine would
    # defeat a plain join. We therefore also search each base dir (and its models/
    # subdir) by basename, so the staged bundle resolves regardless of the config.
    search_dirs: list[Path] = []
    if detection_config_path is not None:
        search_dirs.append(Path(detection_config_path).resolve().parent)
    search_dirs.append(Path(__file__).resolve().parent)
    name = Path(raw).name
    for d in search_dirs:
        for cand in (d / raw, d / name, d / "models" / name):
            if cand.is_file():
                return cand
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
        row = np.array([[float(feat.get(n, np.nan)) for n in names]], dtype=float)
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
    sub150hz_spectral_energy_fraction = e_sub150 / max(total_spec_full_f, np.finfo(float).tiny)
    sub150hz_vs_supra150hz_spectral_energy_ratio = e_sub150 / max(e_supra150, np.finfo(float).tiny)

    # Same full-freq time slice: broadband LF vs narrow HF reference (car rumble vs drone-dominated HF).
    lf_20_200_mask = (freq_axis >= 20.0) & (freq_axis <= 200.0)
    hf_3500_3800_mask = (freq_axis >= 3500.0) & (freq_axis <= 3800.0)
    e_lf_20_200 = (
        float(np.sum(spectral_profile_full_f[lf_20_200_mask])) if np.any(lf_20_200_mask) else 0.0
    )
    e_hf_3500_3800 = (
        float(np.sum(spectral_profile_full_f[hf_3500_3800_mask])) if np.any(hf_3500_3800_mask) else 0.0
    )
    spectral_energy_20_200_over_3500_3800_hz_ratio = e_lf_20_200 / max(e_hf_3500_3800, np.finfo(float).tiny)
    spectral_energy_20_200_over_3500_3800_hz_log1p_ratio = float(
        np.log10(1.0 + max(0.0, spectral_energy_20_200_over_3500_3800_hz_ratio))
    )
    m_lf_20_200 = (
        float(np.mean(spectral_profile_full_f[lf_20_200_mask])) if np.any(lf_20_200_mask) else 0.0
    )
    m_hf_3500_3800 = (
        float(np.mean(spectral_profile_full_f[hf_3500_3800_mask])) if np.any(hf_3500_3800_mask) else 0.0
    )
    spectral_mean_energy_20_200_over_3500_3800_hz_ratio = m_lf_20_200 / max(
        m_hf_3500_3800, np.finfo(float).tiny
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
    return feat_out


def _filter_verbose(verbose: bool) -> bool:
    return bool(verbose or _detection_verbose_logs())


def choose_workers(requested: int) -> int:
    cpu = os.cpu_count() or 1
    if requested and requested > 0:
        return max(1, requested)
    return min(8, max(1, cpu))


def labeled_json_batch_workers(requested: int, n_files: int) -> int:
    """Parallel worker count for ``--labeled-json-dir`` (capped by number of JSON files)."""
    if n_files <= 0:
        return 1
    if requested == 1:
        return 1
    if requested > 1:
        return max(1, min(int(requested), n_files))
    cpu = os.cpu_count() or 4
    return max(1, min(16, max(4, cpu * 2), n_files))


def qst_pipeline_batch_workers(requested: int, n_segments: int) -> int:
    """
    Parallel segment count for ``--qst-chunk-pipeline`` (ThreadPoolExecutor).

    Auto (``--qst-pipeline-max-workers 0``) uses a **moderate** cap so many segments run at once,
    while ``run_chunked_mode`` shrinks inner template/detection process pools when
    ``GANON_QST_PIPELINE_OUTER_WORKERS`` is set (see ``run_qst_chunk_pipeline_cli``) so
    ``outer_threads × inner_processes`` does not oversubscribe the host.
    """
    if n_segments <= 0:
        return 1
    if requested == 1:
        return 1
    if requested > 1:
        return max(1, min(int(requested), n_segments))
    cpu = os.cpu_count() or 8
    cap = min(12, max(4, (cpu * 3 + 2) // 4))
    return max(1, min(cap, n_segments))


def _effective_chunk_pool_workers_for_qst_outer_parallelism(base_workers: int) -> int:
    """
    When the QST chunk pipeline runs multiple segment jobs concurrently, each job's
    ``run_chunked_mode`` would otherwise spawn full-sized process pools. The pipeline sets
    ``GANON_QST_PIPELINE_OUTER_WORKERS`` to the segment thread count; this caps inner pools to
    about ``CPU // outer`` so the machine stays responsive and stragglers are less likely.
    """
    raw = (os.environ.get("GANON_QST_PIPELINE_OUTER_WORKERS") or "").strip()
    if not raw:
        return int(base_workers)
    try:
        outer = int(raw)
    except ValueError:
        return int(base_workers)
    if outer <= 1:
        return int(base_workers)
    cpu = os.cpu_count() or 8
    inner_cap = max(1, cpu // max(1, outer))
    out = max(1, min(int(base_workers), inner_cap))
    if out < int(base_workers):
        _dvprint(
            f"[QST PIPELINE] outer_parallel_segments={outer}: capping inner chunk pool "
            f"workers {int(base_workers)} -> {out} (cpu≈{cpu})"
        )
    return out


_labeled_json_log_lock = threading.Lock()


def _labeled_json_log(msg: str) -> None:
    with _labeled_json_log_lock:
        print(msg, flush=True)


def _run_labeled_json_one_file(
    jp: Path,
    args: argparse.Namespace,
    *,
    secret: str,
    half_sec: float,
    out_dir: Path,
) -> tuple[str, str]:
    """
    Process one label JSON: QST fetch, then either detection summaries or chunk spectrogram export.

    Returns ``(status, detail)`` where ``status`` is ``ok``, ``skip``, or ``fail``.
    """
    pad = timedelta(seconds=half_sec)
    try:
        data = load_json(jp)
    except (OSError, json.JSONDecodeError) as exc:
        return ("skip", f"{jp.name}: cannot read JSON ({exc})")

    hl = human_label_tp_fp(data.get("HumanLabel"))
    if hl is None:
        return ("skip", f"{jp.name}: HumanLabel is not TP or FP")

    try:
        t_start = parse_json_iso_datetime(data.get("StartTime"))
        t_end = parse_json_iso_datetime(data.get("EndTime"))
    except (ValueError, TypeError) as exc:
        return ("skip", f"{jp.name}: StartTime/EndTime ({exc})")

    if t_end <= t_start:
        return ("skip", f"{jp.name}: EndTime must be after StartTime")

    mid = t_start + (t_end - t_start) / 2
    w0 = mid - pad
    w1 = mid + pad
    station = str(data.get("Station") or args.qst_station or "").strip()
    channel = str(data.get("Channel") or args.qst_channel or "").strip()
    if not station or not channel:
        return (
            "skip",
            f"{jp.name}: need Station and Channel in JSON or --qst-station / --qst-channel",
        )

    source_id = resolve_qst_source_id(args, data)
    if not source_id:
        return (
            "skip",
            f"{jp.name}: no QST source_id (set SourceId in JSON or "
            "--qst-source-id or QST_SOURCE_ID / GANON_QST_SOURCE_ID)",
        )

    _labeled_json_log(
        f"[LABELED] {jp.name}  label={hl}  mid={format_qst_utc_z(mid)}  "
        f"QST=[{format_qst_utc_z(w0)} .. {format_qst_utc_z(w1)}]  "
        f"station={station!r} channel={channel!r} source_id={source_id!r}"
    )
    try:
        sig, sr, t_req0, dur, st_ret, net_ret, ch_ret = fetch_qst_audio_core(
            w0,
            w1,
            station=station,
            channel=channel,
            source_id=source_id,
            keycloak_url=str(args.qst_keycloak_url),
            client_id=str(args.qst_client_id),
            api_base=str(args.qst_api_base),
            timeout=float(args.qst_timeout),
            secret=secret,
        )
    except Exception as exc:
        return ("fail", f"{jp.name}: QST ({exc})")

    try:
        ctx, timings = load_runtime_context(
            args,
            preloaded=(sig, sr, t_req0, dur, st_ret, net_ret, ch_ret),
        )
    except Exception as exc:
        return ("fail", f"{jp.name}: context ({exc})")

    if getattr(args, "labeled_json_export_chunk_spectrograms", False):
        try:
            n_chunks = run_labeled_json_chunk_spectrogram_export(
                ctx,
                args,
                out_dir=out_dir,
                stem=jp.stem,
                extra_fields={
                    "HumanLabel": hl,
                    "SourceLabeledJson": str(jp.resolve()),
                },
                timings=timings,
            )
        except Exception as exc:
            return ("fail", f"{jp.name}: spectrogram export ({exc})")
        _labeled_json_log(
            f"[LABELED] {jp.name} -> exported {n_chunks} chunk spectrogram record(s) (NPZ+JSON)"
        )
        return ("ok", jp.name)

    try:
        candidates = run_detection_pipeline(ctx, args, timings)
    except Exception as exc:
        return ("fail", f"{jp.name}: detection ({exc})")

    stop_one = bool(ctx.detection_config.get("stop_after_first_summary_json", False))
    written = write_summary_jsons(
        candidates=candidates,
        output_dir=out_dir,
        start_time=ctx.start_time,
        max_files=1 if stop_one else None,
        full_recording_span=stop_one,
        recording_duration_seconds=float(ctx.duration_seconds),
        extra_json_fields={
            "HumanLabel": hl,
            "SourceLabeledJson": str(jp.resolve()),
        },
        filename_stem_prefix=jp.stem,
    )
    _labeled_json_log(f"[LABELED] {jp.name} -> wrote {len(written)} JSON(s)")
    return ("ok", jp.name)


def detection_time_and_freq_bounds(det: Any, times: np.ndarray, freqs: np.ndarray) -> tuple[float, float, float, float]:
    c0, c1 = det.bbox_cols
    r0, r1 = det.bbox_rows
    c0 = max(0, min(c0, len(times) - 1))
    c1 = max(0, min(c1, len(times) - 1))
    r0 = max(0, min(r0, len(freqs) - 1))
    r1 = max(0, min(r1, len(freqs) - 1))
    return float(times[c0]), float(times[c1]), float(freqs[r0]), float(freqs[r1])


def filter_detections_for_chunk(
    detections: list[Any],
    times: np.ndarray,
    freqs: np.ndarray,
    signal: np.ndarray,
    sample_rate: float,
    detection_config: dict[str, Any],
    harmonic_spec: HarmonicSpec | None,
    verbose: bool = False,
) -> list[Any]:
    if detections is None:
        return []

    min_duration = float(detection_config.get("min_duration", 0.0))
    max_duration = float(detection_config.get("max_duration", 1e6))
    min_bandwidth = float(detection_config.get("min_bandwidth", 0.0))
    max_bandwidth = float(detection_config.get("max_bandwidth", 1e6))
    reject_gaps = bool(detection_config.get("reject_gaps", False))
    count_multiple_same_band = bool(detection_config.get("count_multiple_detections_same_band", False))
    harmonic_requirement = int(detection_config.get("harmonic_requirement", 1))

    loud = _filter_verbose(verbose)
    passed: list[Any] = []
    for i, det in enumerate(detections):
        t0, t1, f0, f1 = detection_time_and_freq_bounds(det, times, freqs)
        duration = abs(t1 - t0)
        bandwidth = abs(f1 - f0)
        if loud:
            print(
                f"[FILTER] det[{i}] peak={float(det.peak_value):.4f} "
                f"t={t0:.3f}-{t1:.3f}s duration={duration:.3f}s "
                f"f={f0:.1f}-{f1:.1f}Hz bandwidth={bandwidth:.1f}Hz"
            )
        if duration < min_duration or duration > max_duration:
            if loud:
                print("[FILTER]  -> REJECTED by duration")
            continue
        if bandwidth < min_bandwidth or bandwidth > max_bandwidth:
            if loud:
                print("[FILTER]  -> REJECTED by bandwidth")
            continue
        if reject_gaps:
            start_sample = int(t0 * sample_rate)
            end_sample = int(t1 * sample_rate)
            start_sample = max(0, min(start_sample, len(signal) - 1))
            end_sample = max(0, min(end_sample, len(signal)))
            if end_sample > start_sample:
                seg = signal[start_sample:end_sample]
                zero_percent = 100.0 * int(np.sum(seg == 0.0)) / len(seg)
                if loud:
                    print(f"[FILTER]  zero_percent={zero_percent:.1f}%")
                if zero_percent > 90.0:
                    if loud:
                        print("[FILTER]  -> REJECTED by gap detection")
                    continue
        passed.append(det)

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


def summary_candidate_passes_filters(min_freq: float, detection_config: dict[str, Any], verbose: bool = False, chunk_idx: int | None = None) -> bool:
    summary_low_freq_max = float(detection_config.get("summary_low_freq_max_hz", 0.0))
    if summary_low_freq_max > 0.0 and min_freq > summary_low_freq_max:
        if _filter_verbose(verbose):
            where = f" chunk={chunk_idx}" if chunk_idx is not None else ""
            print(
                f"[SUMMARY BOX REJECT]{where} summary min freq {min_freq:.1f} Hz > "
                f"allowed {summary_low_freq_max:.1f} Hz"
            )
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
    if not detections:
        return []
    min_duration = float(detection_config.get("min_duration", 0.0))
    max_duration = float(detection_config.get("max_duration", 1e6))
    min_bandwidth = float(detection_config.get("min_bandwidth", 0.0))
    max_bandwidth = float(detection_config.get("max_bandwidth", 1e6))
    reject_gaps = bool(detection_config.get("reject_gaps", False))
    lt = np.asarray(times, dtype=float)
    lf = np.asarray(freqs, dtype=float)
    sig = np.asarray(signal)
    passed: list[Any] = []
    for det in detections:
        c0 = max(0, min(int(det.bbox_cols[0]), len(lt) - 1))
        c1 = max(0, min(int(det.bbox_cols[1]), len(lt) - 1))
        r0 = max(0, min(int(det.bbox_rows[0]), len(lf) - 1))
        r1 = max(0, min(int(det.bbox_rows[1]), len(lf) - 1))
        t0, t1 = float(lt[c0]), float(lt[c1])
        f0, f1 = float(lf[r0]), float(lf[r1])
        duration = abs(t1 - t0)
        bandwidth = abs(f1 - f0)
        if duration < min_duration or duration > max_duration:
            continue
        if bandwidth < min_bandwidth or bandwidth > max_bandwidth:
            continue
        if reject_gaps and not skip_gap_fraction_check and sig.size and sample_rate > 0:
            start_sample = int(t0 * sample_rate)
            end_sample = int(t1 * sample_rate)
            start_sample = max(0, min(start_sample, len(sig) - 1))
            end_sample = max(0, min(end_sample, len(sig)))
            if end_sample > start_sample:
                seg = sig[start_sample:end_sample]
                zero_percent = 100.0 * int(np.sum(seg == 0.0)) / len(seg)
                if zero_percent > 90.0:
                    continue
        passed.append(det)
    return passed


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
) -> bool:
    """Return False when a configured inclusive ``[low, high]`` range rejects ``gap_hz``."""
    rng = _summary_raw_detection_largest_hz_gap_range(detection_config, verbose=verbose)
    if rng is None:
        return True
    lo, hi = rng
    g = float(gap_hz)
    ok = lo <= g <= hi
    if not ok and verbose:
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
    raw_detections: list[Any] | None,
    times: np.ndarray,
    freqs: np.ndarray,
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
    platform = "car" if is_car else "drone"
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
        outside_summary_detections=outside,
        car_band_overlapping_detection_count=car_band_count,
        outside_summary_below_car_filter_freq_max_hz_count=below_car_max_count,
    )


def _try_summary_candidate_from_chunk_result(
    result: dict[str, Any],
    ctx: RuntimeContext,
    harmonic_spec: HarmonicSpec | None,
    run_features: bool,
    args: argparse.Namespace,
) -> SummaryCandidate | None:
    """Return one SummaryCandidate if this chunk yields a passing summary, else None."""
    local_times = np.asarray(result["times_local"])
    local_freqs = np.asarray(result["freqs"])
    raw_worker_detections: list[Any] = list(result.get("detections") or [])
    local_detections = list(raw_worker_detections)
    real_signal_chunk = np.asarray(result["real_signal_chunk"])
    display_sxx_db = np.asarray(result["display_sxx_db"])
    raw_sxx_db = result.get("raw_sxx_db")
    feature_grid = np.asarray(raw_sxx_db) if raw_sxx_db is not None else display_sxx_db
    chunk_start_time = float(result["chunk_start_time"])

    local_detections = filter_detections_for_chunk(
        detections=local_detections,
        times=local_times,
        freqs=local_freqs,
        signal=real_signal_chunk,
        sample_rate=ctx.sample_rate,
        detection_config=ctx.detection_config,
        harmonic_spec=harmonic_spec,
        verbose=args.verbose,
    )
    if not local_detections:
        return None

    start_s_local = min(float(local_times[d.bbox_cols[0]]) for d in local_detections)
    end_s_local = max(float(local_times[d.bbox_cols[1]]) for d in local_detections)
    min_row = min(d.bbox_rows[0] for d in local_detections)
    max_row = max(d.bbox_rows[1] for d in local_detections)
    min_row = max(0, min(min_row, len(local_freqs) - 1))
    max_row = max(0, min(max_row, len(local_freqs) - 1))
    min_f = float(local_freqs[min_row])
    max_f = float(local_freqs[max_row])
    if not summary_candidate_passes_filters(
        min_f, ctx.detection_config, verbose=args.verbose, chunk_idx=int(result["chunk_idx"])
    ):
        return None

    dc = ctx.detection_config
    gap_hz = float(largest_bbox_freq_gap_between_detections_hz(local_detections, local_freqs))
    cctx = f"chunk {int(result['chunk_idx'])} summary (CLI)"
    if not _summary_hz_gap_allowed_by_config(gap_hz, dc, verbose=args.verbose, context=cctx):
        return None

    if run_features:
        local_min_col = int(np.searchsorted(local_times, start_s_local))
        local_max_col = int(np.searchsorted(local_times, end_s_local))
        local_min_col = max(0, min(local_min_col, len(local_times) - 1))
        local_max_col = max(0, min(local_max_col, len(local_times) - 1))
        local_min_row = max(0, min(min_row, len(local_freqs) - 1))
        local_max_row = max(0, min(max_row, len(local_freqs) - 1))
        features = compute_summary_features_from_arrays(
            display_sxx_db=feature_grid,
            times=local_times,
            freqs=local_freqs,
            min_col=local_min_col,
            max_col=local_max_col,
            min_row=local_min_row,
            max_row=local_max_row,
            chunk_detections=local_detections,
            real_signal_chunk=real_signal_chunk,
            sample_rate=ctx.sample_rate,
            start_seconds=start_s_local,
            end_seconds=end_s_local,
            feature_fmin_hz=dc.get("feature_freq_min_hz"),
            feature_fmax_hz=dc.get("feature_freq_max_hz"),
        )
    else:
        features = {}

    features = _features_with_summary_raw_detection_largest_hz_gap(features, gap_hz)

    accept_low_tp = bool(getattr(args, "emit_summary_json_despite_tp_threshold", False))
    ok_ml, ml_prob, p1, p2 = tp_model_evaluate_summary(
        features,
        dc,
        ctx.detection_config_path,
        f"chunk {int(result['chunk_idx'])} summary (CLI)",
        accept_below_threshold=accept_low_tp,
    )
    if not ok_ml:
        return None

    sum_t0 = float(start_s_local + chunk_start_time)
    sum_t1 = float(end_s_local + chunk_start_time)
    return build_summary_candidate_with_car_and_outside(
        chunk_idx=int(result["chunk_idx"]),
        start_seconds=sum_t0,
        end_seconds=sum_t1,
        min_freq=min_f,
        max_freq=max_f,
        correlation=max(float(d.peak_value) for d in local_detections),
        station=ctx.station or "unknown_station",
        network=ctx.network,
        channel=ctx.channel,
        features=features,
        prob_tp=ml_prob,
        prob_tp_stage1=p1,
        prob_tp_stage2=p2,
        raw_detections=raw_worker_detections,
        summary_member_detections=local_detections,
        times=local_times,
        freqs=local_freqs,
        signal=real_signal_chunk,
        sample_rate=ctx.sample_rate,
        dc=dc,
        sum_t0=sum_t0,
        sum_t1=sum_t1,
        sum_f0=min_f,
        sum_f1=max_f,
        chunk_start_time=float(chunk_start_time),
    )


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
) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for i, cand in enumerate(candidates, start=1):
        if full_recording_span and recording_duration_seconds > 0.0:
            abs_start = start_time
            abs_end = start_time + timedelta(seconds=float(recording_duration_seconds))
        else:
            abs_start = start_time + timedelta(seconds=cand.start_seconds)
            abs_end = start_time + timedelta(seconds=cand.end_seconds)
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
            "Features": features_for_tp_model_and_json(cand.features),
        }
        if cand.prob_tp is not None:
            payload["ProbTP"] = float(cand.prob_tp)
        if getattr(cand, "prob_tp_stage1", None) is not None:
            payload["ProbTPStage1"] = float(cand.prob_tp_stage1)
        if getattr(cand, "prob_tp_stage2", None) is not None:
            payload["ProbTPStage2"] = float(cand.prob_tp_stage2)
        payload["SummaryRawDetectionCount"] = int(
            getattr(cand, "summary_raw_detection_count", 0) or 0
        )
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
        if filename_stem_prefix:
            base = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(filename_stem_prefix))[:120]
            tfrag = _detection_start_filename_fragment(abs_start, max_len=80)
            stem = f"{base}_{tfrag}"
            stem = "".join(c if c.isalnum() or c in "-_" else "_" for c in stem)[:200]
            path = output_dir / f"{stem}_summary_detection_{i:06d}{suffix}.json"
        else:
            safe_time = str(abs_start.isoformat()).replace(":", "").replace("-", "").replace("T", "_").replace("+00:00", "Z")
            station = cand.station if cand.station else "unknown_station"
            path = output_dir / f"{station}_{safe_time}_summary_detection_{i:06d}{suffix}.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        written.append(path)
        if max_files is not None and len(written) >= max_files:
            break
    return written


# -----------------------------
# Workers
# -----------------------------


def _hydrate_wav_directory_chunk_task(task: dict[str, Any]) -> dict[str, Any]:
    """Load one directory tile from disk; used so we never hold all directory WAVs in RAM at once."""
    if not task.get("defer_wav_directory_load"):
        return task
    out = dict(task)
    module_root = str(Path(str(out["module_root"])).expanduser().resolve())
    if module_root not in sys.path:
        sys.path.insert(0, module_root)
    from data_loader import load_wav_file

    wav_path = Path(str(out["wav_path"]))
    data, fs, start_time, _, _meta = load_wav_data_with_meta(load_wav_file, wav_path)
    if start_time is None:
        raise RuntimeError(f"Could not determine start time for {wav_path}")
    ref = float(out["sample_rate_ref"])
    if abs(float(fs) - ref) > 1e-3:
        raise RuntimeError(f"Sample rate mismatch in directory WAVs: {fs} != {ref}")
    pad_seconds = float(out.get("pad_seconds") or 0.0)
    pad_enabled = bool(out.get("pad_enabled", False))
    real_signal_chunk = np.asarray(data)
    if real_signal_chunk.ndim != 1:
        real_signal_chunk = real_signal_chunk.reshape(-1)
    if pad_enabled and pad_seconds > 0.0:
        pad_samples = int(round(pad_seconds * float(fs)))
        signal_chunk = np.pad(real_signal_chunk, (pad_samples, pad_samples), mode="constant")
    else:
        signal_chunk = real_signal_chunk
    out["signal_chunk"] = signal_chunk
    out["real_signal_chunk"] = real_signal_chunk
    out["sample_rate"] = float(fs)
    out.pop("defer_wav_directory_load", None)
    out.pop("sample_rate_ref", None)
    return out


def _template_chunk_worker(task: dict[str, Any]) -> dict[str, Any] | None:
    if task.get("defer_wav_directory_load"):
        task = _hydrate_wav_directory_chunk_task(dict(task))
    module_root = str(Path(task["module_root"]).expanduser().resolve())
    if module_root not in sys.path:
        sys.path.insert(0, module_root)
    from template_matcher import run_template_bank

    signal_chunk = np.asarray(task["signal_chunk"])
    real_signal_chunk = np.asarray(task["real_signal_chunk"])
    freqs, times, raw_sxx_db, proc_fs = compute_spectrogram(
        signal=signal_chunk,
        sample_rate=float(task["sample_rate"]),
        decimation_factor=int(task["decimation_factor"]),
        window_seconds=float(task["window_seconds"]),
        overlap_percent=float(task["overlap_percent"]),
    )

    real_duration_s = len(real_signal_chunk) / float(task["sample_rate"])
    real_start_s = float(task["pad_seconds"])
    real_end_s = real_start_s + real_duration_s
    real_col_mask = (times >= real_start_s) & (times <= real_end_s)
    if not np.any(real_col_mask):
        return None

    valid_col_mask = build_valid_col_mask(
        times=times,
        real_col_mask=real_col_mask,
        real_signal_chunk=real_signal_chunk,
        sample_rate=float(task["sample_rate"]),
        pad_seconds=real_start_s,
        gap_seconds_threshold=float(task.get("gap_whitening_min_seconds", 0.0)),
    )
    display = apply_whitening_with_valid_mask(
        raw_sxx_db,
        valid_col_mask=valid_col_mask,
        vertical=bool(task["vertical_whiten"]),
        horizontal=bool(task["horizontal_whiten"]),
    )

    cropped_times_local = times[real_col_mask] - real_start_s
    if int(task["decimation_factor"]) == 1:
        # Snap column times to the integer-sample grid they actually sit on. The
        # raw axis is (col_sample/fs - pad_seconds), so a larger zero-pad injects
        # more float rounding, which leaks through int(t*fs) gap checks downstream
        # and makes detections depend on pad size. Snapping makes the time axis --
        # and thus the whole pipeline -- invariant to the pad we chose for the STFT.
        cropped_times_local = np.round(cropped_times_local * proc_fs) / proc_fs
    cropped_display = display[:, real_col_mask]
    cropped_raw = raw_sxx_db[:, real_col_mask]
    global_times = cropped_times_local + float(task["chunk_start_time"])

    roi_seconds = task.get("roi_seconds")
    if roi_seconds is not None:
        roi_start, roi_end = roi_seconds
        time_mask_roi = (global_times >= roi_start) & (global_times <= roi_end)
        if not np.any(time_mask_roi):
            out_roi: dict[str, Any] = {
                "chunk_idx": int(task["chunk_idx"]),
                "freqs": freqs,
                "proc_fs": proc_fs,
                "times_local": cropped_times_local,
                "template_responses": {name: np.full((len(freqs), len(cropped_times_local)), np.nan, dtype=np.float64) for name in task["template_bank"].keys()},
                "real_signal_chunk": real_signal_chunk,
                "chunk_start_time": float(task["chunk_start_time"]),
                "display_sxx_db": cropped_display,
                "raw_sxx_db": cropped_raw,
            }
            if task.get("wav_path"):
                out_roi["wav_path"] = task["wav_path"]
            return out_roi
        col_idx = np.where(time_mask_roi)[0]
        c0, c1 = int(col_idx[0]), int(col_idx[-1]) + 1
        roi_image = cropped_display[:, c0:c1]
        local_responses = run_template_bank(roi_image, task["template_bank"])
        expanded_responses = {}
        for name, resp in local_responses.items():
            full_resp = np.full((len(freqs), len(cropped_times_local)), np.nan, dtype=np.float64)
            full_resp[:, c0:c1] = resp
            expanded_responses[name] = full_resp
        cropped_local_responses = expanded_responses
    else:
        local_responses = run_template_bank(cropped_display, task["template_bank"])
        cropped_local_responses = {name: resp for name, resp in local_responses.items()}

    out: dict[str, Any] = {
        "chunk_idx": int(task["chunk_idx"]),
        "freqs": freqs,
        "proc_fs": proc_fs,
        "times_local": cropped_times_local,
        "template_responses": cropped_local_responses,
        "real_signal_chunk": real_signal_chunk,
        "chunk_start_time": float(task["chunk_start_time"]),
        "display_sxx_db": cropped_display,
        "raw_sxx_db": cropped_raw,
    }
    if task.get("wav_path"):
        out["wav_path"] = task["wav_path"]
    return out


def _spectrogram_export_chunk_worker(task: dict[str, Any]) -> dict[str, Any] | None:
    """Whitened chunk spectrogram only (no templates / detection). Picklable for ProcessPoolExecutor."""
    signal_chunk = np.asarray(task["signal_chunk"])
    real_signal_chunk = np.asarray(task["real_signal_chunk"])
    sample_rate = float(task["sample_rate"])
    freqs, times, raw_sxx_db, proc_fs = compute_spectrogram(
        signal=signal_chunk,
        sample_rate=sample_rate,
        decimation_factor=int(task["decimation_factor"]),
        window_seconds=float(task["window_seconds"]),
        overlap_percent=float(task["overlap_percent"]),
    )

    real_duration_s = len(real_signal_chunk) / sample_rate
    real_start_s = float(task["pad_seconds"])
    real_end_s = real_start_s + real_duration_s
    real_col_mask = (times >= real_start_s) & (times <= real_end_s)
    if not np.any(real_col_mask):
        return None

    valid_col_mask = build_valid_col_mask(
        times=times,
        real_col_mask=real_col_mask,
        real_signal_chunk=real_signal_chunk,
        sample_rate=sample_rate,
        pad_seconds=real_start_s,
        gap_seconds_threshold=float(task.get("gap_whitening_min_seconds", 0.0)),
    )
    display = apply_whitening_with_valid_mask(
        raw_sxx_db,
        valid_col_mask=valid_col_mask,
        vertical=bool(task["vertical_whiten"]),
        horizontal=bool(task["horizontal_whiten"]),
    )

    cropped_times_local = times[real_col_mask] - real_start_s
    global_times = np.asarray(cropped_times_local + float(task["chunk_start_time"]), dtype=np.float64)
    cropped_display = display[:, real_col_mask]
    cropped_raw = raw_sxx_db[:, real_col_mask]

    roi_seconds = task.get("roi_seconds")
    if roi_seconds is not None:
        roi_start, roi_end = roi_seconds
        time_mask_roi = (global_times >= roi_start) & (global_times <= roi_end)
        if not np.any(time_mask_roi):
            return None
        col_idx = np.where(time_mask_roi)[0]
        c0, c1 = int(col_idx[0]), int(col_idx[-1]) + 1
        cropped_display = cropped_display[:, c0:c1]
        cropped_raw = cropped_raw[:, c0:c1]
        global_times = global_times[c0:c1]

    out: dict[str, Any] = {
        "chunk_idx": int(task["chunk_idx"]),
        "freqs": freqs,
        "display_sxx_db": cropped_display,
        "times_sec_from_clip_start": global_times,
        "chunk_start_sec": float(task["chunk_start_time"]),
        "real_duration_sec": float(real_duration_s),
        "sample_rate": sample_rate,
    }
    if bool(task.get("export_include_raw_sxx")):
        out["raw_sxx_db"] = cropped_raw
    return out


def _detect_chunk_worker(task: dict[str, Any]) -> dict[str, Any]:
    module_root = str(Path(task["module_root"]).expanduser().resolve())
    if module_root not in sys.path:
        sys.path.insert(0, module_root)
    from template_matcher import stack_correlation_maps
    from detection_utils import detect_all_templates

    local_template_responses = task["template_responses"]
    local_stacked = stack_correlation_maps(local_template_responses, mode="max")
    detections, _ = detect_all_templates(
        responses={"stacked": local_stacked},
        high_mode=task["threshold_mode"],
        high_value=task["high_value"],
        low_mode=task["threshold_mode"],
        low_value=task["low_value"],
        max_detections_per_template=int(task["max_detections_per_template"]),
    )
    out: dict[str, Any] = {
        "chunk_idx": int(task["chunk_idx"]),
        "chunk_start_time": float(task["chunk_start_time"]),
        "detections": detections,
        "times_local": np.asarray(task["times_local"]),
        "freqs": np.asarray(task["freqs"]),
        "real_signal_chunk": np.asarray(task["real_signal_chunk"]),
        "display_sxx_db": np.asarray(task["display_sxx_db"]),
    }
    if task.get("raw_sxx_db") is not None:
        out["raw_sxx_db"] = np.asarray(task["raw_sxx_db"])
    return out


def _fused_chunk_worker(task: dict[str, Any]) -> dict[str, Any] | None:
    """Template match + threshold detection in ONE worker (same math as
    _template_chunk_worker -> _detect_chunk_worker, fused).

    The two-pool design ships every chunk's spectrogram + template responses
    (~10 MB) back to the parent and again into a detect pool, even when the
    chunk has zero detections — on ambient blobs that pickle traffic is ~75 %
    of the run. Here the big arrays live and die in-process; the result carries
    them ONLY when the chunk actually fired (or the caller asked for them via
    ``keep_chunk_arrays`` for spectrogram stitching). The parent's summary /
    TP-gate / cascade path consumes the same result shape unchanged.
    """
    res = _template_chunk_worker(task)
    if res is None:
        return None
    out: dict[str, Any] = {
        "chunk_idx": int(res["chunk_idx"]),
        "chunk_start_time": float(res["chunk_start_time"]),
    }
    if task.get("wav_path"):
        out["wav_path"] = task["wav_path"]
    if not res["template_responses"]:
        # Parity with the two-pool parent, which drops these chunks before the
        # detect pool (`if not result["template_responses"]: continue`).
        out["detections"] = []
        return out
    from template_matcher import stack_correlation_maps
    from detection_utils import detect_all_templates

    local_stacked = stack_correlation_maps(res["template_responses"], mode="max")
    detections, _ = detect_all_templates(
        responses={"stacked": local_stacked},
        high_mode=task["threshold_mode"],
        high_value=task["high_value"],
        low_mode=task["threshold_mode"],
        low_value=task["low_value"],
        max_detections_per_template=int(task["max_detections_per_template"]),
    )
    out["detections"] = detections
    out["times_local"] = res["times_local"]
    out["freqs"] = res["freqs"]
    if detections or task.get("keep_chunk_arrays"):
        out["real_signal_chunk"] = res["real_signal_chunk"]
        out["display_sxx_db"] = res["display_sxx_db"]
        if res.get("raw_sxx_db") is not None:
            out["raw_sxx_db"] = res["raw_sxx_db"]
    return out


# -----------------------------
# Context loading
# -----------------------------

def load_runtime_context(
    args: argparse.Namespace,
    *,
    preloaded: tuple[np.ndarray, float, datetime, float, str, str, str] | None = None,
    reuse_configs_templates: tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None = None,
) -> tuple[RuntimeContext, dict[str, float]]:
    timings: dict[str, float] = {}
    t0 = time.perf_counter()
    module_root = str(Path(args.module_root).expanduser().resolve())
    if module_root not in sys.path:
        sys.path.insert(0, module_root)
    from data_loader import load_wav_file
    from template_bank_io import load_template_bank
    timings["initialize"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    if reuse_configs_templates is not None:
        main_cfg = copy.deepcopy(reuse_configs_templates[0])
        det_cfg = reuse_configs_templates[1]
        timings["read_configs"] = 0.0
    else:
        main_cfg = load_main_config(args.config)
        det_cfg = load_json(args.detection_config)
        timings["read_configs"] = time.perf_counter() - t0

    spec_cfg = main_cfg.get("spectrogram", {})
    template_chunking_cfg = dict(main_cfg.get("template_chunking", {}))
    chunk_source = str(template_chunking_cfg.get("chunk_source", "loaded_wav")).lower().strip()

    t0 = time.perf_counter()
    if preloaded is not None:
        signal, fs, start_time, duration, station, network, channel = preloaded
        signal = np.asarray(signal)
        source_kind = "qst"
        source_wav = None
        source_wav_dir = None
    elif args.wav_dir:
        signal, fs, start_time, duration, station, network, channel = probe_wav_directory_for_context(
            load_wav_file, args.wav_dir
        )
        source_kind = "wav_directory"
        source_wav = None
        source_wav_dir = str(Path(args.wav_dir).expanduser().resolve())
    elif args.qst:
        signal, fs, start_time, duration, station, network, channel = fetch_qst_audio_to_signal(args)
        source_kind = "qst"
        source_wav = None
        source_wav_dir = None
    else:
        data, fs, start_time, duration = load_wav_file(args.wav)
        if data is None:
            raise RuntimeError(f"Failed to load WAV file: {args.wav}")
        meta = parse_standard_wav_filename(args.wav) or {}
        station = str(meta.get("station", ""))
        network = str(meta.get("network", ""))
        channel = str(meta.get("channel", ""))
        if meta.get("start_time") is not None:
            start_time = meta["start_time"]
        signal = np.asarray(data)
        source_kind = "single_wav"
        source_wav = str(Path(args.wav).expanduser().resolve())
        source_wav_dir = None
    timings["read_wav"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    if reuse_configs_templates is not None:
        template_bank = reuse_configs_templates[2]
        if not template_bank:
            raise RuntimeError("Template bank is empty")
        timings["read_templates"] = 0.0
    else:
        template_bank = load_template_bank(args.template_bank)
        if not template_bank:
            raise RuntimeError("Template bank is empty")
        timings["read_templates"] = time.perf_counter() - t0

    if preloaded is not None:
        template_chunking_cfg.setdefault("chunk_source", "loaded_wav")
    elif args.wav_dir:
        template_chunking_cfg["chunk_source"] = "wav_directory"
        template_chunking_cfg["enabled"] = bool(template_chunking_cfg.get("enabled", True))
    elif args.qst:
        template_chunking_cfg.setdefault("chunk_source", "loaded_wav")

    if (
        bool(getattr(args, "qst_chunk_pipeline", False))
        and preloaded is not None
        and bool(getattr(args, "qst_pipeline_disable_template_chunking", False))
    ):
        template_chunking_cfg["enabled"] = False

    roi_seconds = compute_time_roi_seconds(
        roi_start_utc=args.roi_start_utc,
        roi_end_utc=args.roi_end_utc,
        data_start_time=start_time if start_time is not None else EPOCH,
        data_duration_seconds=float(duration),
    )

    ctx = RuntimeContext(
        signal=np.asarray(signal),
        sample_rate=float(fs),
        start_time=start_time if start_time is not None else EPOCH,
        duration_seconds=float(duration),
        station=station,
        network=network,
        channel=channel,
        decimation_factor=int(spec_cfg.get("default_decimation", 1)),
        window_seconds=float(spec_cfg.get("default_window_seconds", 0.25)),
        overlap_percent=float(spec_cfg.get("default_overlap_percent", 90)),
        vertical_whiten=bool(spec_cfg.get("vertical_whiten", False)),
        horizontal_whiten=bool(spec_cfg.get("horizontal_whiten", False)),
        template_chunking_cfg=template_chunking_cfg,
        detection_config=det_cfg,
        template_bank=template_bank,
        roi_seconds=roi_seconds,
        source_kind=source_kind,
        source_wav=source_wav,
        source_wav_dir=source_wav_dir,
        detection_config_path=Path(args.detection_config).expanduser().resolve(),
    )
    return ctx, timings


# -----------------------------
# Full mode
# -----------------------------

def run_full_mode(ctx: RuntimeContext, args: argparse.Namespace, timings: dict[str, float]) -> list[SummaryCandidate]:
    from template_matcher import run_template_bank, stack_correlation_maps
    from detection_utils import detect_all_templates

    pad_enabled = bool(ctx.template_chunking_cfg.get("pad_wav_with_zeros", False))
    pad_seconds = float(ctx.template_chunking_cfg.get("pad_seconds_each_side", 27.5)) if pad_enabled else 0.0
    gap_whitening_min_seconds = float(ctx.detection_config.get("gap_whitening_min_seconds", 2.0))

    t0 = time.perf_counter()
    freqs, times_axis, display_sxx_db, raw_sxx_db, proc_fs = compute_search_spectrogram_for_signal(
        signal=ctx.signal,
        sample_rate=ctx.sample_rate,
        decimation_factor=ctx.decimation_factor,
        window_seconds=ctx.window_seconds,
        overlap_percent=ctx.overlap_percent,
        vertical_whiten=ctx.vertical_whiten,
        horizontal_whiten=ctx.horizontal_whiten,
        pad_enabled=pad_enabled,
        pad_seconds=pad_seconds,
        gap_whitening_min_seconds=gap_whitening_min_seconds,
    )
    timings["create_initial_spectrogram"] = time.perf_counter() - t0

    if args.save_combined_spectrogram_npz:
        save_spectrogram_npz(args.save_combined_spectrogram_npz, display_sxx_db, freqs, times_axis, ctx.start_time)

    t0 = time.perf_counter()
    search_image, _search_times, col0, col1 = slice_time_roi(display_sxx_db, times_axis, ctx.roi_seconds)
    local_responses = run_template_bank(search_image, ctx.template_bank)
    if not local_responses:
        raise RuntimeError("Template matching produced no responses")
    full_responses = {}
    for name, resp in local_responses.items():
        full = np.full((len(freqs), len(times_axis)), np.nan, dtype=np.float64)
        full[:, col0:col1] = resp
        full_responses[name] = full
    timings["run_templates"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    detection_source = ctx.detection_config.get("detection_source", "Stacked Correlation")
    if detection_source == "Stacked Correlation":
        stacked = stack_correlation_maps(full_responses, mode="max")
        template_responses = {"stacked": stacked}
    else:
        template_responses = dict(full_responses)
    timings["create_correlation_matrix"] = time.perf_counter() - t0

    harmonic_text = str(ctx.detection_config.get("harmonics_allowed", ""))
    harmonic_spec = parse_harmonic_spec(harmonic_text) if harmonic_text.strip() else None
    threshold_mode = str(ctx.detection_config.get("threshold_mode", "percentile"))
    high_threshold = float(ctx.detection_config.get("high_threshold", 99.5))
    low_threshold = float(ctx.detection_config.get("low_threshold", 98.0))
    chunk_duration = float(ctx.detection_config.get("chunk_duration", 0.0))
    min_consecutive = int(ctx.detection_config.get("min_consecutive_chunks", 1))
    run_features = bool(ctx.detection_config.get("run_features", True))
    stop_after_first = bool(ctx.detection_config.get("stop_after_first_summary_json", False))
    accept_low_tp = bool(getattr(args, "emit_summary_json_despite_tp_threshold", False))

    candidates: list[SummaryCandidate] = []
    detector_start = time.perf_counter()

    if chunk_duration <= 0 or times_axis is None or len(times_axis) == 0:
        detections, _ = detect_all_templates(
            responses=template_responses,
            high_mode=threshold_mode,
            high_value=high_threshold,
            low_mode=threshold_mode,
            low_value=low_threshold,
            max_detections_per_template=int(args.max_detections_per_template),
        )
        raw_before_full = list(detections)
        filtered = filter_detections_for_chunk(
            detections=detections,
            times=times_axis,
            freqs=freqs,
            signal=ctx.signal,
            sample_rate=ctx.sample_rate,
            detection_config=ctx.detection_config,
            harmonic_spec=harmonic_spec,
            verbose=args.verbose,
        )
        if filtered:
            start_s = min(float(times_axis[d.bbox_cols[0]]) for d in filtered)
            end_s = max(float(times_axis[d.bbox_cols[1]]) for d in filtered)
            min_row = min(d.bbox_rows[0] for d in filtered)
            max_row = max(d.bbox_rows[1] for d in filtered)
            min_row = max(0, min(min_row, len(freqs) - 1))
            max_row = max(0, min(max_row, len(freqs) - 1))
            min_f = float(freqs[min_row])
            max_f = float(freqs[max_row])
            if summary_candidate_passes_filters(min_f, ctx.detection_config, verbose=args.verbose, chunk_idx=0):
                dc = ctx.detection_config
                gap_hz = float(largest_bbox_freq_gap_between_detections_hz(filtered, freqs))
                if _summary_hz_gap_allowed_by_config(
                    gap_hz, dc, verbose=args.verbose, context="full-mode summary (CLI)"
                ):
                    if run_features:
                        min_col = int(np.searchsorted(times_axis, start_s))
                        max_col = int(np.searchsorted(times_axis, end_s))
                        min_col = max(0, min(min_col, len(times_axis) - 1))
                        max_col = max(0, min(max_col, len(times_axis) - 1))
                        min_row = max(0, min(min_row, len(freqs) - 1))
                        max_row = max(0, min(max_row, len(freqs) - 1))
                        features = compute_summary_features_from_arrays(
                            display_sxx_db=raw_sxx_db,
                            times=times_axis,
                            freqs=freqs,
                            min_col=min_col,
                            max_col=max_col,
                            min_row=min_row,
                            max_row=max_row,
                            chunk_detections=filtered,
                            real_signal_chunk=ctx.signal,
                            sample_rate=ctx.sample_rate,
                            start_seconds=start_s,
                            end_seconds=end_s,
                            feature_fmin_hz=dc.get("feature_freq_min_hz"),
                            feature_fmax_hz=dc.get("feature_freq_max_hz"),
                        )
                    else:
                        features = {}
                    features = _features_with_summary_raw_detection_largest_hz_gap(features, gap_hz)
                    ok_ml, ml_prob, p1, p2 = tp_model_evaluate_summary(
                        features,
                        dc,
                        ctx.detection_config_path,
                        "full-mode summary (CLI)",
                        accept_below_threshold=accept_low_tp,
                    )
                    if ok_ml:
                        candidates.append(
                            build_summary_candidate_with_car_and_outside(
                                chunk_idx=0,
                                start_seconds=float(start_s),
                                end_seconds=float(end_s),
                                min_freq=min_f,
                                max_freq=max_f,
                                correlation=max(float(d.peak_value) for d in filtered),
                                station=ctx.station or "unknown_station",
                                network=ctx.network,
                                channel=ctx.channel,
                                features=features,
                                prob_tp=ml_prob,
                                prob_tp_stage1=p1,
                                prob_tp_stage2=p2,
                                raw_detections=raw_before_full,
                                summary_member_detections=filtered,
                                times=times_axis,
                                freqs=freqs,
                                signal=ctx.signal,
                                sample_rate=ctx.sample_rate,
                                dc=dc,
                                sum_t0=float(start_s),
                                sum_t1=float(end_s),
                                sum_f0=min_f,
                                sum_f1=max_f,
                                chunk_start_time=0.0,
                            )
                        )
    else:
        total_duration = float(times_axis[-1] - times_axis[0])
        num_chunks = int(np.ceil(total_duration / chunk_duration))
        for chunk_idx in range(num_chunks):
            chunk_start_time = float(times_axis[0] + chunk_idx * chunk_duration)
            chunk_end_time = min(chunk_start_time + chunk_duration, float(times_axis[-1]))
            col_start = int(np.searchsorted(times_axis, chunk_start_time))
            col_end = int(np.searchsorted(times_axis, chunk_end_time))
            if col_end <= col_start:
                continue
            chunk_responses = {name: corr[:, col_start:col_end] for name, corr in template_responses.items()}
            detections, _ = detect_all_templates(
                responses=chunk_responses,
                high_mode=threshold_mode,
                high_value=high_threshold,
                low_mode=threshold_mode,
                low_value=low_threshold,
                max_detections_per_template=int(args.max_detections_per_template),
            )
            for det in detections:
                det.peak_col += col_start
                det.bbox_cols = (det.bbox_cols[0] + col_start, det.bbox_cols[1] + col_start)
            raw_before_slice = list(detections)
            filtered = filter_detections_for_chunk(
                detections=detections,
                times=times_axis,
                freqs=freqs,
                signal=ctx.signal,
                sample_rate=ctx.sample_rate,
                detection_config=ctx.detection_config,
                harmonic_spec=harmonic_spec,
                verbose=args.verbose,
            )
            if filtered:
                start_s = min(float(times_axis[d.bbox_cols[0]]) for d in filtered)
                end_s = max(float(times_axis[d.bbox_cols[1]]) for d in filtered)
                min_row = min(d.bbox_rows[0] for d in filtered)
                max_row = max(d.bbox_rows[1] for d in filtered)
                min_row = max(0, min(min_row, len(freqs) - 1))
                max_row = max(0, min(max_row, len(freqs) - 1))
                min_f = float(freqs[min_row])
                max_f = float(freqs[max_row])
                if summary_candidate_passes_filters(min_f, ctx.detection_config, verbose=args.verbose, chunk_idx=chunk_idx):
                    dc = ctx.detection_config
                    gap_hz = float(largest_bbox_freq_gap_between_detections_hz(filtered, freqs))
                    if _summary_hz_gap_allowed_by_config(
                        gap_hz,
                        dc,
                        verbose=args.verbose,
                        context=f"full-mode time-chunk {chunk_idx} summary (CLI)",
                    ):
                        if run_features:
                            min_col = int(np.searchsorted(times_axis, start_s))
                            max_col = int(np.searchsorted(times_axis, end_s))
                            min_col = max(0, min(min_col, len(times_axis) - 1))
                            max_col = max(0, min(max_col, len(times_axis) - 1))
                            min_row = max(0, min(min_row, len(freqs) - 1))
                            max_row = max(0, min(max_row, len(freqs) - 1))
                            features = compute_summary_features_from_arrays(
                                display_sxx_db=raw_sxx_db,
                                times=times_axis,
                                freqs=freqs,
                                min_col=min_col,
                                max_col=max_col,
                                min_row=min_row,
                                max_row=max_row,
                                chunk_detections=filtered,
                                real_signal_chunk=ctx.signal,
                                sample_rate=ctx.sample_rate,
                                start_seconds=start_s,
                                end_seconds=end_s,
                                feature_fmin_hz=dc.get("feature_freq_min_hz"),
                                feature_fmax_hz=dc.get("feature_freq_max_hz"),
                            )
                        else:
                            features = {}
                        features = _features_with_summary_raw_detection_largest_hz_gap(features, gap_hz)
                        ok_ml, ml_prob, p1, p2 = tp_model_evaluate_summary(
                            features,
                            dc,
                            ctx.detection_config_path,
                            f"full-mode time-chunk {chunk_idx} summary (CLI)",
                            accept_below_threshold=accept_low_tp,
                        )
                        if ok_ml:
                            candidates.append(
                                build_summary_candidate_with_car_and_outside(
                                    chunk_idx=chunk_idx,
                                    start_seconds=float(start_s),
                                    end_seconds=float(end_s),
                                    min_freq=min_f,
                                    max_freq=max_f,
                                    correlation=max(float(d.peak_value) for d in filtered),
                                    station=ctx.station or "unknown_station",
                                    network=ctx.network,
                                    channel=ctx.channel,
                                    features=features,
                                    prob_tp=ml_prob,
                                    prob_tp_stage1=p1,
                                    prob_tp_stage2=p2,
                                    raw_detections=raw_before_slice,
                                    summary_member_detections=filtered,
                                    times=times_axis,
                                    freqs=freqs,
                                    signal=ctx.signal,
                                    sample_rate=ctx.sample_rate,
                                    dc=dc,
                                    sum_t0=float(start_s),
                                    sum_t1=float(end_s),
                                    sum_f0=min_f,
                                    sum_f1=max_f,
                                    chunk_start_time=0.0,
                                )
                            )
                            if stop_after_first and min_consecutive <= 1:
                                # print(
                                #     f"[STOP] stop_after_first_summary_json: first hit in time-chunk "
                                #     f"{chunk_idx}; skipping remaining chunks."
                                # )
                                break
            del detections, filtered, chunk_responses
            gc.collect()

    timings["run_detector_over_correlation_matrix"] = time.perf_counter() - detector_start
    valid_indices = valid_chunk_indices(candidates, min_consecutive)
    out = [cand for cand in candidates if cand.chunk_idx in valid_indices]
    if stop_after_first and out:
        return out[:1]
    return out


# -----------------------------
# Chunked mode
# -----------------------------


def effective_signal_chunk_duration_seconds(ctx: RuntimeContext) -> float:
    """
    Seconds of *real* audio per chunk for ``build_chunk_tasks_from_single_wav`` (tiling the waveform).

    Precedence:
      1) ``template_chunking.chunk_duration_seconds`` from the GANON ``--config`` if > 0
      2) ``detection_config.chunk_duration`` if > 0 (legacy fallback when (1) is unset)
      3) 5.0s default

    ``detection_config.chunk_duration`` is also read in ``run_full_mode`` as the time step (seconds)
    along the **correlation map** when slicing detections; that is independent of this waveform tile
    length. When both are set, waveform chunking follows ``template_chunking`` so the two can differ.
    """
    tmpl = float(ctx.template_chunking_cfg.get("chunk_duration_seconds", 0.0) or 0.0)
    if tmpl > 0.0:
        return tmpl
    det = float(ctx.detection_config.get("chunk_duration", 0.0) or 0.0)
    if det > 0.0:
        return det
    return 5.0


def _stft_frame_params(sample_rate: float, window_seconds: float, overlap_percent: float) -> tuple[int, int]:
    """(nperseg, hop) in original-signal samples, mirroring compute_spectrogram."""
    nperseg = max(8, int(round(window_seconds * sample_rate)))
    noverlap = min(int(round(nperseg * overlap_percent / 100.0)), nperseg - 1)
    hop = max(1, nperseg - noverlap)
    return nperseg, hop


def _stft_safe_pad_samples(config_pad_samples: int, nperseg: int, hop: int) -> int:
    """
    Smallest zero-pad (<= configured) that leaves every *real* spectrogram column
    bit-identical to the configured pad.

    A spectrogram column's STFT window spans nperseg samples, so nperseg of pad on
    each side fully populates even the edge real columns -- any pad beyond that only
    produces columns that get cropped away. We then keep the pad congruent to the
    configured pad modulo the STFT hop, so the column-time grid is unchanged and the
    exact same columns are selected as "real" with the exact same values.
    """
    if config_pad_samples <= 0:
        return config_pad_samples
    margin = nperseg
    if config_pad_samples <= margin:
        return config_pad_samples
    delta = (config_pad_samples - margin) % hop
    return margin + delta


def _pad_trim_enabled() -> bool:
    """STFT pad-trim on the chunked path. GANON_PAD_TRIM=0 restores the full configured pad."""
    return os.environ.get("GANON_PAD_TRIM", "1").strip().lower() not in ("0", "false", "no", "off")


def _fused_chunks_enabled() -> bool:
    """Fused template+detect chunk worker. GANON_FUSED_CHUNKS=0 restores the two-pool path."""
    return os.environ.get("GANON_FUSED_CHUNKS", "1").strip().lower() not in ("0", "false", "no", "off")


def build_chunk_tasks_from_single_wav(ctx: RuntimeContext, args: argparse.Namespace) -> list[dict[str, Any]]:
    chunk_duration = effective_signal_chunk_duration_seconds(ctx)
    det_cd = float(ctx.detection_config.get("chunk_duration", 0.0) or 0.0)
    tmpl_cd = float(ctx.template_chunking_cfg.get("chunk_duration_seconds", 0.0) or 0.0)
    if tmpl_cd > 0.0 and abs(chunk_duration - tmpl_cd) < 1e-9:
        src = "template_chunking.chunk_duration_seconds (--config)"
    elif det_cd > 0.0 and abs(chunk_duration - det_cd) < 1e-9:
        src = "detection_config.chunk_duration (fallback; correlation-map step in full mode)"
    else:
        src = "default(5.0s)"
    # print(
    #     f"[CHUNK] signal chunk duration: {chunk_duration:.6g}s (from {src}; "
    #     f"template_chunking.chunk_duration_seconds={tmpl_cd:.6g}, "
    #     f"detection_config.chunk_duration={det_cd:.6g})"
    # )
    pad_enabled = bool(ctx.template_chunking_cfg.get("pad_wav_with_zeros", False))
    pad_seconds = float(ctx.template_chunking_cfg.get("pad_seconds_each_side", 27.5)) if pad_enabled else 0.0
    chunk_samples = int(round(chunk_duration * ctx.sample_rate))
    pad_samples = int(round(pad_seconds * ctx.sample_rate))
    # Trim the zero-pad to the minimum the STFT needs (bit-identical real columns),
    # avoiding the spectrogram/whiten work the cropped-away pad columns cost.
    if pad_enabled and pad_samples > 0 and ctx.decimation_factor == 1 and _pad_trim_enabled():
        nperseg, hop = _stft_frame_params(ctx.sample_rate, ctx.window_seconds, ctx.overlap_percent)
        eff_pad_samples = _stft_safe_pad_samples(pad_samples, nperseg, hop)
        if eff_pad_samples != pad_samples:
            print(
                f"[CHUNK] pad trimmed for STFT: {pad_samples} -> {eff_pad_samples} samples "
                f"({pad_samples / ctx.sample_rate:.4g}s -> {eff_pad_samples / ctx.sample_rate:.4g}s each side; "
                f"real columns unchanged)"
            )
        pad_samples = eff_pad_samples
        pad_seconds = pad_samples / ctx.sample_rate
    tasks: list[dict[str, Any]] = []
    for chunk_idx, start_sample in enumerate(range(0, len(ctx.signal), chunk_samples)):
        end_sample = min(start_sample + chunk_samples, len(ctx.signal))
        real_signal_chunk = ctx.signal[start_sample:end_sample]
        if real_signal_chunk is None or len(real_signal_chunk) < 8:
            continue
        if pad_enabled and pad_samples > 0:
            signal_chunk = np.pad(real_signal_chunk, (pad_samples, pad_samples), mode="constant")
            pad_seconds_local = pad_seconds
        else:
            signal_chunk = real_signal_chunk
            pad_seconds_local = 0.0
        tasks.append({
            "chunk_idx": chunk_idx,
            "signal_chunk": signal_chunk,
            "real_signal_chunk": real_signal_chunk,
            "sample_rate": ctx.sample_rate,
            "decimation_factor": ctx.decimation_factor,
            "window_seconds": ctx.window_seconds,
            "overlap_percent": ctx.overlap_percent,
            "horizontal_whiten": ctx.horizontal_whiten,
            "vertical_whiten": ctx.vertical_whiten,
            "pad_seconds": pad_seconds_local,
            "template_bank": ctx.template_bank,
            "chunk_start_time": float(start_sample / ctx.sample_rate),
            "module_root": args.module_root,
            "roi_seconds": ctx.roi_seconds,
            "gap_whitening_min_seconds": float(ctx.detection_config.get("gap_whitening_min_seconds", 2.0)),
        })
    return tasks


def build_labeled_json_spectrogram_export_tasks(
    ctx: RuntimeContext, args: argparse.Namespace
) -> list[dict[str, Any]]:
    """
    One spectrogram export task per labeled JSON: the entire QST-fetched waveform as ``chunk_idx=0``.

    ``build_chunk_tasks_from_single_wav`` would tile the clip using ``template_chunking.chunk_duration_seconds``
    (then ``detection_config.chunk_duration`` as fallback), which can still yield multiple tiles per QST
    window. Labeled-json export is expected to be **one** NPZ+JSON per input summary file.
    """
    real_signal_chunk = np.asarray(ctx.signal)
    if real_signal_chunk.size < 8:
        return []
    pad_enabled = bool(ctx.template_chunking_cfg.get("pad_wav_with_zeros", False))
    pad_seconds = (
        float(ctx.template_chunking_cfg.get("pad_seconds_each_side", 27.5)) if pad_enabled else 0.0
    )
    if pad_enabled and pad_seconds > 0.0:
        pad_samples = int(round(pad_seconds * ctx.sample_rate))
        signal_chunk = np.pad(real_signal_chunk, (pad_samples, pad_samples), mode="constant")
        pad_seconds_local = pad_seconds
    else:
        signal_chunk = real_signal_chunk
        pad_seconds_local = 0.0
    return [
        {
            "chunk_idx": 0,
            "signal_chunk": signal_chunk,
            "real_signal_chunk": real_signal_chunk,
            "sample_rate": ctx.sample_rate,
            "decimation_factor": ctx.decimation_factor,
            "window_seconds": ctx.window_seconds,
            "overlap_percent": ctx.overlap_percent,
            "horizontal_whiten": ctx.horizontal_whiten,
            "vertical_whiten": ctx.vertical_whiten,
            "pad_seconds": pad_seconds_local,
            "template_bank": ctx.template_bank,
            "chunk_start_time": 0.0,
            "module_root": args.module_root,
            "roi_seconds": ctx.roi_seconds,
            "gap_whitening_min_seconds": float(
                ctx.detection_config.get("gap_whitening_min_seconds", 2.0)
            ),
        }
    ]


def build_chunk_tasks_from_wav_dir(ctx: RuntimeContext, args: argparse.Namespace) -> list[dict[str, Any]]:
    """Build metadata-only tasks; audio is loaded per chunk in the worker (see ``defer_wav_directory_load``)."""
    from data_loader import load_wav_file

    wav_dir = ctx.source_wav_dir or args.wav_dir
    if not wav_dir:
        raise RuntimeError("No WAV directory was provided for chunk source mode")
    wav_files = sorted_wav_files_from_dir(wav_dir)
    pad_enabled = bool(ctx.template_chunking_cfg.get("pad_wav_with_zeros", False))
    pad_seconds_cfg = float(ctx.template_chunking_cfg.get("pad_seconds_each_side", 27.5)) if pad_enabled else 0.0
    pad_seconds_local = float(pad_seconds_cfg) if pad_enabled and pad_seconds_cfg > 0.0 else 0.0
    use_pad = bool(pad_enabled and pad_seconds_local > 0.0)

    tasks: list[dict[str, Any]] = []
    first_start_time: datetime | None = None
    fs_ref = float(ctx.sample_rate)

    # Trim the zero-pad to the minimum the STFT needs (bit-identical real columns);
    # all directory WAVs are enforced to fs_ref, so one trim covers every tile.
    if use_pad and ctx.decimation_factor == 1 and _pad_trim_enabled():
        pad_samples_cfg = int(round(pad_seconds_local * fs_ref))
        nperseg, hop = _stft_frame_params(fs_ref, ctx.window_seconds, ctx.overlap_percent)
        eff_pad_samples = _stft_safe_pad_samples(pad_samples_cfg, nperseg, hop)
        if eff_pad_samples != pad_samples_cfg:
            print(
                f"[CHUNK] pad trimmed for STFT: {pad_samples_cfg} -> {eff_pad_samples} samples "
                f"({pad_samples_cfg / fs_ref:.4g}s -> {eff_pad_samples / fs_ref:.4g}s each side; "
                f"real columns unchanged)"
            )
        pad_seconds_local = eff_pad_samples / fs_ref

    for chunk_idx, wav_path in enumerate(wav_files):
        p = Path(wav_path)
        n_i, fs_i = _wav_frame_count_and_fs(p, load_wav_file)
        if abs(fs_i - fs_ref) > 1e-6:
            raise RuntimeError(f"Sample rate mismatch in directory WAVs: {fs_i} != {fs_ref}")
        if n_i < 8:
            continue
        meta = parse_standard_wav_filename(str(p)) or {}
        if meta.get("start_time") is not None:
            start_time = meta["start_time"]
        else:
            data_u, _fs_u, st_u, _dur_u = load_wav_file(str(p))
            if data_u is None or st_u is None:
                raise RuntimeError(f"Could not determine start time for {p}")
            start_time = st_u
        if first_start_time is None:
            first_start_time = start_time
        chunk_start_time = (start_time - first_start_time).total_seconds()
        tasks.append({
            "chunk_idx": chunk_idx,
            "wav_path": str(p.resolve()),
            "chunk_start_time": float(chunk_start_time),
            "defer_wav_directory_load": True,
            "sample_rate_ref": fs_ref,
            "pad_seconds": pad_seconds_local,
            "pad_enabled": use_pad,
            "decimation_factor": ctx.decimation_factor,
            "window_seconds": ctx.window_seconds,
            "overlap_percent": ctx.overlap_percent,
            "horizontal_whiten": ctx.horizontal_whiten,
            "vertical_whiten": ctx.vertical_whiten,
            "template_bank": ctx.template_bank,
            "module_root": args.module_root,
            "roi_seconds": ctx.roi_seconds,
            "gap_whitening_min_seconds": float(ctx.detection_config.get("gap_whitening_min_seconds", 2.0)),
        })
    return tasks


def stitch_chunk_spectrograms(results: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    if not results:
        return None
    results = sorted(results, key=lambda x: x["chunk_idx"])
    freq_ref = None
    stitched_spec_parts: list[np.ndarray] = []
    stitched_times_parts: list[np.ndarray] = []
    for result in results:
        freqs_chunk = np.asarray(result["freqs"])
        if freq_ref is None:
            freq_ref = freqs_chunk
        elif len(freq_ref) != len(freqs_chunk) or not np.allclose(freq_ref, freqs_chunk):
            raise RuntimeError("Chunk spectrogram frequency axes do not match")
        stitched_spec_parts.append(np.asarray(result["display_sxx_db"]))
        tl = np.asarray(result["times_local"], dtype=float)
        stitched_times_parts.append(tl + float(result["chunk_start_time"]))
    stitched_display_sxx_db = np.hstack(stitched_spec_parts)
    stitched_times = (
        np.concatenate(stitched_times_parts) if stitched_times_parts else np.array([], dtype=float)
    )
    n_cols = stitched_display_sxx_db.shape[1]
    if stitched_times.size != n_cols:
        print(
            f"[STITCH] stitched_times length {stitched_times.size} != matrix cols {n_cols}; "
            "clamping or padding to matrix width."
        )
        if stitched_times.size > n_cols:
            stitched_times = stitched_times[:n_cols]
        elif stitched_times.size < n_cols:
            if stitched_times.size >= 2:
                dt_fill = float(np.median(np.diff(stitched_times)))
            elif stitched_times.size == 1:
                dt_fill = 0.05
            else:
                dt_fill = 0.01
            dt_fill = max(dt_fill, 1e-9)
            base = float(stitched_times[-1]) if stitched_times.size else 0.0
            n_need = n_cols - stitched_times.size
            extra = base + dt_fill * np.arange(1, n_need + 1, dtype=float)
            stitched_times = np.concatenate([stitched_times, extra]) if stitched_times.size else extra
    return stitched_display_sxx_db, freq_ref, stitched_times


def _chunk_detection_pool_workers(requested_cap: int, n_tasks: int) -> int:
    """Match template pool parallelism by default (up to choose_workers cap, e.g. 8). Set GANON_CHUNK_DETECTION_WORKERS to lower RAM use."""
    raw = os.environ.get("GANON_CHUNK_DETECTION_WORKERS", "").strip()
    if raw:
        try:
            w = max(1, int(raw))
        except ValueError:
            w = requested_cap
    else:
        w = requested_cap
    return min(max(1, w), max(1, requested_cap), max(1, n_tasks))


def _run_chunked_mode_wav_directory_sequential(
    ctx: RuntimeContext,
    args: argparse.Namespace,
    timings: dict[str, float],
    tasks: list[dict[str, Any]],
    harmonic_spec: Any,
    threshold_mode: str,
    high_threshold: float,
    low_threshold: float,
    min_consecutive: int,
    run_features: bool,
    stop_after_first: bool,
) -> list[SummaryCandidate]:
    """
    WAV-directory mode: template match + detection one file at a time.

    The multiprocessing template pool would otherwise force either (a) holding every tile's
    padded waveform in ``tasks`` before submit, or (b) retaining every chunk's spectrogram in
    ``results`` while workers finish — both blow RAM on ~10k+ tiles.
    """
    wd = ctx.source_wav_dir or args.wav_dir
    print(
        f"[WAV-DIR] Sequential per-file pipeline: {len(tasks)} chunk(s) from {Path(str(wd)).resolve()} "
        f"(one tile in memory at a time; no batch of all spectrograms).",
        flush=True,
    )
    if args.save_stitched_spectrogram_npz:
        print(
            "[WAV-DIR] Skipping --save-stitched-spectrogram-npz (requires all chunk spectrograms in RAM).",
            flush=True,
        )
    # if stop_after_first and min_consecutive <= 1:
    #     print(
    #         "[STOP] stop_after_first_summary_json=true and min_consecutive_chunks<=1: "
    #         "processing chunks in ascending chunk_idx until the first passing summary.",
    #         flush=True,
    #     )
    # elif stop_after_first and min_consecutive > 1:
    #     print(
    #         "[STOP] stop_after_first_summary_json=true but min_consecutive_chunks>1: "
    #         "processing every chunk sequentially, then emitting at most one JSON.",
    #         flush=True,
    #     )

    candidates: list[SummaryCandidate] = []
    n_nonempty_template = 0
    t_tmpl_acc = 0.0
    t_det_acc = 0.0
    n_tasks = len(tasks)
    log_detail = 5

    for i, task in enumerate(tasks):
        wp = task.get("wav_path")
        if n_tasks >= 5000 and i > 0 and i % 2000 == 0:
            print(f"[WAV-DIR] progress: {i}/{n_tasks} chunks", flush=True)

        t_a = time.perf_counter()
        result = _template_chunk_worker(task)
        t_tmpl_acc += time.perf_counter() - t_a

        if result is None:
            if wp and i < log_detail:
                print(
                    f"[WAV-DIR] templates skipped (no usable ROI): {Path(wp).name}  "
                    f"chunk_idx={task['chunk_idx']}",
                    flush=True,
                )
            continue
        n_nonempty_template += 1
        if wp and i < log_detail:
            print(
                f"[WAV-DIR] templates OK: {Path(wp).name}  chunk_idx={result['chunk_idx']}",
                flush=True,
            )

        if not result.get("template_responses"):
            del result
            continue

        tdet: dict[str, Any] = {
            "chunk_idx": result["chunk_idx"],
            "chunk_start_time": result["chunk_start_time"],
            "template_responses": result["template_responses"],
            "times_local": result["times_local"],
            "freqs": result["freqs"],
            "real_signal_chunk": result["real_signal_chunk"],
            "display_sxx_db": result["display_sxx_db"],
            "threshold_mode": threshold_mode,
            "high_value": high_threshold,
            "low_value": low_threshold,
            "max_detections_per_template": int(args.max_detections_per_template),
            "module_root": args.module_root,
        }
        if result.get("raw_sxx_db") is not None:
            tdet["raw_sxx_db"] = result["raw_sxx_db"]
        if result.get("wav_path"):
            tdet["wav_path"] = result["wav_path"]

        t_b = time.perf_counter()
        det_result = _detect_chunk_worker(tdet)
        t_det_acc += time.perf_counter() - t_b

        if wp and i < log_detail:
            print(
                f"[WAV-DIR] detection pass: {Path(wp).name}  chunk_idx={det_result['chunk_idx']}",
                flush=True,
            )

        cand = _try_summary_candidate_from_chunk_result(
            det_result, ctx, harmonic_spec, run_features, args
        )
        if cand is not None:
            candidates.append(cand)
        del result, tdet, det_result
        gc.collect()

        if stop_after_first and min_consecutive <= 1 and cand is not None:
            # print(
            #     f"[STOP] First passing summary from chunk_idx={int(candidates[-1].chunk_idx)}; stopping.",
            #     flush=True,
            # )
            break

    if n_nonempty_template == 0:
        raise RuntimeError("All chunk template jobs failed")

    timings["run_templates"] = t_tmpl_acc
    timings["create_initial_spectrogram"] = 0.0
    timings["create_correlation_matrix"] = 0.0
    timings["run_detector_over_correlation_matrix"] = t_det_acc

    valid_indices = valid_chunk_indices(candidates, min_consecutive)
    out = [cand for cand in candidates if cand.chunk_idx in valid_indices]
    if stop_after_first and out:
        return out[:1]
    return out


def run_chunked_mode(ctx: RuntimeContext, args: argparse.Namespace, timings: dict[str, float]) -> list[SummaryCandidate]:
    harmonic_text = str(ctx.detection_config.get("harmonics_allowed", ""))
    harmonic_spec = parse_harmonic_spec(harmonic_text) if harmonic_text.strip() else None
    threshold_mode = str(ctx.detection_config.get("threshold_mode", "percentile"))
    high_threshold = float(ctx.detection_config.get("high_threshold", 99.5))
    low_threshold = float(ctx.detection_config.get("low_threshold", 98.0))
    min_consecutive = int(ctx.detection_config.get("min_consecutive_chunks", 1))
    run_features = bool(ctx.detection_config.get("run_features", True))
    stop_after_first = bool(ctx.detection_config.get("stop_after_first_summary_json", False))

    chunk_source = str(ctx.template_chunking_cfg.get("chunk_source", "loaded_wav")).lower().strip()

    t0 = time.perf_counter()
    if chunk_source == "wav_directory":
        tasks = build_chunk_tasks_from_wav_dir(ctx, args)
    else:
        tasks = build_chunk_tasks_from_single_wav(ctx, args)
    if not tasks:
        raise RuntimeError("No valid chunks were prepared")

    max_workers = choose_workers(args.max_workers)
    max_workers = _effective_chunk_pool_workers_for_qst_outer_parallelism(max_workers)
    if chunk_source == "wav_directory":
        return _run_chunked_mode_wav_directory_sequential(
            ctx,
            args,
            timings,
            tasks,
            harmonic_spec,
            threshold_mode,
            high_threshold,
            low_threshold,
            min_consecutive,
            run_features,
            stop_after_first,
        )

    if args.verbose:
        print(f"[CHUNK TEMPLATES] source={chunk_source} tasks={len(tasks)} max_workers={max_workers}")
    fused = _fused_chunks_enabled()

    if fused and stop_after_first and min_consecutive <= 1 and not args.save_stitched_spectrogram_npz:
        # In-process sequential early-stop (pre-merge v4 behavior): ascending
        # chunk order, stop at the first passing summary, NO process pool. This
        # is the production validator's path (stop_after_first=true, 5 s
        # candidate = one chunk) — pool spawn was its entire warm latency.
        for t in sorted(tasks, key=lambda t: int(t["chunk_idx"])):
            t["threshold_mode"] = threshold_mode
            t["high_value"] = high_threshold
            t["low_value"] = low_threshold
            t["max_detections_per_template"] = int(args.max_detections_per_template)
        seq_candidates: list[SummaryCandidate] = []
        for t in sorted(tasks, key=lambda t: int(t["chunk_idx"])):
            try:
                result = _fused_chunk_worker(t)
            except Exception as e:
                print(f"[CHUNK TEMPLATES] skipped chunk={int(t['chunk_idx'])}: {e}", flush=True)
                continue
            if result is None or not result.get("detections"):
                continue
            cand = _try_summary_candidate_from_chunk_result(
                result, ctx, harmonic_spec, run_features, args
            )
            if cand is not None:
                seq_candidates.append(cand)
                break
        timings["run_templates"] = time.perf_counter() - t0
        timings["create_initial_spectrogram"] = 0.0
        timings["create_correlation_matrix"] = 0.0
        timings["run_detector_over_correlation_matrix"] = 0.0
        valid_indices = valid_chunk_indices(seq_candidates, min_consecutive)
        out = [cand for cand in seq_candidates if cand.chunk_idx in valid_indices]
        return out[:1] if out else out

    if fused:
        keep_arrays = bool(args.save_stitched_spectrogram_npz)
        for t in tasks:
            t["threshold_mode"] = threshold_mode
            t["high_value"] = high_threshold
            t["low_value"] = low_threshold
            t["max_detections_per_template"] = int(args.max_detections_per_template)
            if keep_arrays:
                t["keep_chunk_arrays"] = True
    chunk_worker = _fused_chunk_worker if fused else _template_chunk_worker
    results: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=max_workers) as executor:
        future_map = {executor.submit(chunk_worker, task): task for task in tasks}
        for future in as_completed(future_map):
            task = future_map[future]
            try:
                result = future.result()
            except Exception as e:
                # An un-processable chunk (e.g. a short/sparse segment whose
                # spectrogram is smaller than a template) can't yield a match ->
                # skip it rather than killing the run. Valid chunks never throw.
                print(f"[CHUNK TEMPLATES] skipped chunk={int(task['chunk_idx'])}: {e}", flush=True)
                continue
            wp = task.get("wav_path")
            if result is not None:
                results.append(result)
                if chunk_source == "wav_directory" and wp:
                    print(
                        f"[WAV-DIR] templates OK: {Path(wp).name}  chunk_idx={result['chunk_idx']}",
                        flush=True,
                    )
                elif args.verbose:
                    print(f"[CHUNK TEMPLATES] finished chunk={result['chunk_idx']}")
            elif chunk_source == "wav_directory" and wp:
                print(
                    f"[WAV-DIR] templates skipped (no usable ROI): {Path(wp).name}  "
                    f"chunk_idx={task['chunk_idx']}",
                    flush=True,
                )
            elif args.verbose:
                print(f"[CHUNK TEMPLATES] empty result for chunk={task['chunk_idx']}")

    if not results:
        raise RuntimeError("All chunk template jobs failed")

    results.sort(key=lambda x: x["chunk_idx"])
    timings["run_templates"] = time.perf_counter() - t0
    timings["create_initial_spectrogram"] = 0.0
    timings["create_correlation_matrix"] = 0.0

    if args.save_stitched_spectrogram_npz:
        stitched = stitch_chunk_spectrograms(results)
        if stitched is not None:
            stitched_display_sxx_db, stitched_freqs, stitched_times = stitched
            save_spectrogram_npz(args.save_stitched_spectrogram_npz, stitched_display_sxx_db, stitched_freqs, stitched_times, ctx.start_time)

    detector_start = time.perf_counter()

    if fused:
        # Detection already ran inside the fused workers; chunks with no
        # detections came back slim (no spectrogram arrays), so this loop only
        # touches the firing chunks. Same summary/TP path as the two-pool mode.
        fused_candidates: list[SummaryCandidate] = []
        for result in results:
            if not result.get("detections"):
                continue
            cand = _try_summary_candidate_from_chunk_result(
                result, ctx, harmonic_spec, run_features, args
            )
            if cand is not None:
                fused_candidates.append(cand)
                if stop_after_first and min_consecutive <= 1:
                    break
        del results
        gc.collect()
        timings["run_detector_over_correlation_matrix"] = time.perf_counter() - detector_start
        valid_indices = valid_chunk_indices(fused_candidates, min_consecutive)
        out = [cand for cand in fused_candidates if cand.chunk_idx in valid_indices]
        if stop_after_first and out:
            return out[:1]
        return out

    det_tasks = []
    for result in results:
        if not result["template_responses"]:
            continue
        tdet: dict[str, Any] = {
            "chunk_idx": result["chunk_idx"],
            "chunk_start_time": result["chunk_start_time"],
            "template_responses": result["template_responses"],
            "times_local": result["times_local"],
            "freqs": result["freqs"],
            "real_signal_chunk": result["real_signal_chunk"],
            "display_sxx_db": result["display_sxx_db"],
            "threshold_mode": threshold_mode,
            "high_value": high_threshold,
            "low_value": low_threshold,
            "max_detections_per_template": int(args.max_detections_per_template),
            "module_root": args.module_root,
        }
        if result.get("raw_sxx_db") is not None:
            tdet["raw_sxx_db"] = result["raw_sxx_db"]
        if result.get("wav_path"):
            tdet["wav_path"] = result["wav_path"]
        det_tasks.append(tdet)

    det_results: list[dict[str, Any]] = []
    candidates: list[SummaryCandidate] = []

    if det_tasks:
        if stop_after_first and min_consecutive <= 1:
            # print(
            #     "[STOP] stop_after_first_summary_json=true and min_consecutive_chunks<=1: "
            #     "running per-chunk detection in ascending chunk_idx order until first hit."
            # )
            for task in sorted(det_tasks, key=lambda t: int(t["chunk_idx"])):
                wp = task.get("wav_path")
                if chunk_source == "wav_directory" and wp:
                    print(
                        f"[WAV-DIR] detecting: {Path(wp).name}  chunk_idx={task['chunk_idx']}",
                        flush=True,
                    )
                try:
                    result = _detect_chunk_worker(task)
                except Exception as e:
                    print(f"[CHUNK DETECTION] skipped chunk={int(task['chunk_idx'])}: {e}", flush=True)
                    continue
                det_results.append(result)
                cand = _try_summary_candidate_from_chunk_result(
                    result, ctx, harmonic_spec, run_features, args
                )
                if cand is not None:
                    candidates.append(cand)
                    # print(
                    #     f"[STOP] First passing summary from chunk_idx={result['chunk_idx']}; "
                    #     "skipping remaining chunk detections."
                    # )
                    break
                if chunk_source == "wav_directory" and wp:
                    print(
                        f"[WAV-DIR] detection done (no summary): {Path(wp).name}  chunk_idx={result['chunk_idx']}",
                        flush=True,
                    )
                elif args.verbose:
                    print(f"[CHUNK DETECTION] finished chunk={result['chunk_idx']} (no summary)")
        else:
            # if stop_after_first and min_consecutive > 1:
            #     print(
            #         "[STOP] stop_after_first_summary_json=true but min_consecutive_chunks>1: "
            #         "running all chunk detections in parallel, then emitting at most one JSON."
            #     )
            det_workers = _chunk_detection_pool_workers(max_workers, len(det_tasks))
            if det_workers < max_workers:
                _dvprint(
                    f"[CHUNK DETECTION] GANON_CHUNK_DETECTION_WORKERS cap: using {det_workers} worker(s) "
                    f"(max_workers={max_workers})"
                )
            with ProcessPoolExecutor(max_workers=det_workers) as executor:
                future_map = {executor.submit(_detect_chunk_worker, task): task for task in det_tasks}
                for future in as_completed(future_map):
                    dtask = future_map[future]
                    try:
                        result = future.result()
                    except Exception as e:
                        print(f"[CHUNK DETECTION] skipped chunk={int(dtask['chunk_idx'])}: {e}", flush=True)
                        continue
                    det_results.append(result)
                    wp = dtask.get("wav_path")
                    if chunk_source == "wav_directory" and wp:
                        print(
                            f"[WAV-DIR] detection done: {Path(wp).name}  chunk_idx={result['chunk_idx']}",
                            flush=True,
                        )
                    elif args.verbose:
                        print(f"[CHUNK DETECTION] finished chunk={result['chunk_idx']}")
            det_results.sort(key=lambda x: x["chunk_idx"])

            for result in det_results:
                cand = _try_summary_candidate_from_chunk_result(
                    result, ctx, harmonic_spec, run_features, args
                )
                if cand is not None:
                    candidates.append(cand)
                gc.collect()

    del results, det_results
    gc.collect()
    timings["run_detector_over_correlation_matrix"] = time.perf_counter() - detector_start
    valid_indices = valid_chunk_indices(candidates, min_consecutive)
    out = [cand for cand in candidates if cand.chunk_idx in valid_indices]
    if stop_after_first and out:
        return out[:1]
    return out


def _safe_labeled_export_stem(stem: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in str(stem))[:200]


def run_labeled_json_chunk_spectrogram_export(
    ctx: RuntimeContext,
    args: argparse.Namespace,
    *,
    out_dir: Path,
    stem: str,
    extra_fields: dict[str, Any],
    timings: dict[str, float],
) -> int:
    """
    For labeled-json QST windows: one whitened spectrogram for the **entire** fetched clip (``chunk_idx=0``),
    write ``{stem}_spectrogram_chunk_000000.npz`` + matching JSON (one pair per input label JSON).
    """
    export_t0 = time.perf_counter()
    tasks_full = build_labeled_json_spectrogram_export_tasks(ctx, args)
    include_raw = bool(getattr(args, "labeled_json_export_include_raw_sxx", False))
    tasks: list[dict[str, Any]] = []
    for t in tasks_full:
        d = {k: v for k, v in t.items() if k != "template_bank"}
        d["export_include_raw_sxx"] = include_raw
        tasks.append(d)
    if not tasks:
        raise RuntimeError("No valid time chunks for spectrogram export")

    max_workers = choose_workers(args.max_workers)
    max_workers = _effective_chunk_pool_workers_for_qst_outer_parallelism(max_workers)
    print(
        f"[LABELED EXPORT] spectrogram-only: n_chunks={len(tasks)} (full QST clip per label JSON) "
        f"max_workers={max_workers} (no detection; NPZ + JSON per chunk)"
    )
    results: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=max_workers) as executor:
        future_map = {executor.submit(_spectrogram_export_chunk_worker, t): t for t in tasks}
        for future in as_completed(future_map):
            r = future.result()
            if r is not None:
                results.append(r)
    if not results:
        raise RuntimeError("All chunk spectrogram export jobs failed (empty ROI or too-short chunks?)")

    results.sort(key=lambda x: int(x["chunk_idx"]))
    timings["labeled_spectrogram_export_chunks"] = time.perf_counter() - export_t0

    safe_stem = _safe_labeled_export_stem(stem)
    out_dir.mkdir(parents=True, exist_ok=True)
    recording_start = ctx.start_time
    n_written = 0
    for r in results:
        cidx = int(r["chunk_idx"])
        npz_name = f"{safe_stem}_spectrogram_chunk_{cidx:06d}.npz"
        json_name = f"{safe_stem}_spectrogram_chunk_{cidx:06d}.json"
        npz_path = out_dir / npz_name

        npz_kw: dict[str, Any] = {
            "display_sxx_db": np.asarray(r["display_sxx_db"]),
            "freqs": np.asarray(r["freqs"]),
            "times_sec_from_clip_start": np.asarray(r["times_sec_from_clip_start"]),
            "sample_rate": float(r["sample_rate"]),
        }
        if "raw_sxx_db" in r:
            npz_kw["raw_sxx_db"] = np.asarray(r["raw_sxx_db"])
        np.savez_compressed(npz_path, **npz_kw)

        chunk_start_sec = float(r["chunk_start_sec"])
        real_dur = float(r["real_duration_sec"])
        t0_abs = recording_start + timedelta(seconds=chunk_start_sec)
        t1_abs = t0_abs + timedelta(seconds=real_dur)

        arrays = ["display_sxx_db", "freqs", "times_sec_from_clip_start", "sample_rate"]
        if "raw_sxx_db" in npz_kw:
            arrays.append("raw_sxx_db")
        payload: dict[str, Any] = {
            "Schema": "ganon_labeled_chunk_spectrogram_v1",
            "StartTime": t0_abs.isoformat(),
            "EndTime": t1_abs.isoformat(),
            "RecordingStartUtc": recording_start.isoformat(),
            "Station": ctx.station or "",
            "Network": ctx.network or "",
            "Channel": ctx.channel or "",
            "ChunkIndex": cidx,
            "ChunkStartSec": chunk_start_sec,
            "RealChunkDurationSec": real_dur,
            "SpectrogramNpz": npz_name,
            "SpectrogramNpzArrays": arrays,
            "SpectrogramNotes": (
                "times_sec_from_clip_start: spectrogram column centers in seconds from RecordingStartUtc; "
                "display_sxx_db: whitened dB spectrogram aligned to those times."
            ),
            "SampleRate": float(r["sample_rate"]),
            "NumFreqBins": int(np.asarray(r["freqs"]).size),
            "NumTimeColumns": int(np.asarray(r["display_sxx_db"]).shape[1]),
        }
        for k, v in extra_fields.items():
            if k not in payload:
                payload[k] = v

        with open(out_dir / json_name, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        n_written += 1

    return n_written


def run_detection_pipeline(ctx: RuntimeContext, args: argparse.Namespace, timings: dict[str, float]) -> list[SummaryCandidate]:
    """Run full or chunked detection after ``ctx`` is built (single WAV, QST, or preloaded QST window)."""
    chunk_cfg = ctx.template_chunking_cfg or {}
    chunk_mode = bool(chunk_cfg.get("enabled", False)) or bool(args.wav_dir)
    chunk_source_cfg = str(chunk_cfg.get("chunk_source", "loaded_wav")).lower().strip()
    if args.wav_dir:
        effective_chunk_source = "wav_directory"
    elif args.qst or getattr(args, "labeled_json_dir", None):
        effective_chunk_source = f"qst (chunk_source={chunk_source_cfg})"
    else:
        effective_chunk_source = chunk_source_cfg

    if chunk_mode:
        # print("[MODE] Detection pipeline: CHUNKED")
        # print(f"[MODE] Effective chunk source: {effective_chunk_source}")
        eff_single = effective_signal_chunk_duration_seconds(ctx)
        det_cd = float(ctx.detection_config.get("chunk_duration", 0.0) or 0.0)
        tmpl_cd = float(chunk_cfg.get("chunk_duration_seconds", 0.0) or 0.0)
        # print(
        #     "[MODE] Chunk settings: "
        #     f"effective_signal_chunk_seconds(WAV tiles)={eff_single:.6g} "
        #     f"(template_chunking.chunk_duration_seconds={tmpl_cd:.6g}; "
        #     f"detection_config.chunk_duration={det_cd:.6g} is correlation-map time step in full mode), "
        #     f"pad_wav_with_zeros={bool(chunk_cfg.get('pad_wav_with_zeros', False))}, "
        #     f"pad_seconds_each_side={float(chunk_cfg.get('pad_seconds_each_side', 27.5))}"
        # )
        if args.wav_dir:
            # print("[MODE] --wav-dir supplied, forcing chunked wav-directory mode.")
            pass
    else:
        # print("[MODE] Detection pipeline: FULL (non-chunked)")
        pass

    # stop_after_first_summary_json: informational print removed (was [STOP] ...).
    if args.wav_dir and (args.save_combined_wav or args.save_combined_spectrogram_npz):
        print(
            "[WAV-DIR] Skipping --save-combined-wav / --save-combined-spectrogram-npz: stitching the whole "
            "directory into one waveform is disabled in lightweight directory mode (avoids OOM). "
            "Use a single --wav for those exports, or omit these flags.",
            flush=True,
        )

    if args.verbose:
        print(f"station={ctx.station!r} network={ctx.network!r} channel={ctx.channel!r}")
        print(f"source_kind={ctx.source_kind!r} chunk_mode={chunk_mode}")
        if args.qst or getattr(args, "labeled_json_dir", None):
            # print("[MODE] Waveform from QST API (--qst)")
            pass
        print(f"template_chunking_cfg={ctx.template_chunking_cfg}")
        print(f"run_features={bool(ctx.detection_config.get('run_features', True))}")
        if ctx.roi_seconds is not None:
            print(f"roi_seconds={ctx.roi_seconds}")

    if chunk_mode:
        return run_chunked_mode(ctx, args, timings)
    return run_full_mode(ctx, args, timings)


def _run_qst_pipeline_segment(payload: dict[str, Any]) -> tuple[str, str, int]:
    """One QST window: fetch, detect, write summary JSON(s), optionally save segment WAV."""
    chunk_idx = int(payload["chunk_idx"])
    t0 = payload["t0"]
    t1 = payload["t1"]
    args = payload["args"]
    secret = str(payload["secret"])
    reuse = payload["reuse"]
    wav_dir: Path | None = payload.get("wav_dir")
    out_dir: Path = payload["out_dir"]
    net_token = str(payload.get("wav_network") or "UNK").strip() or "UNK"
    segment_total = int(payload.get("segment_total") or 0)

    source_id = resolve_qst_source_id(args)
    station = str(payload.get("qst_station_override") or args.qst_station or "").strip()
    channel = str(payload.get("qst_channel_override") or args.qst_channel or "").strip()
    if not station or not channel:
        return (
            "fail",
            f"chunk {chunk_idx} UTC {format_qst_utc_z(t0)} .. {format_qst_utc_z(t1)}: missing station/channel",
            chunk_idx,
        )
    sensor_label = f"{station}/{channel}"

    span = f"{format_qst_utc_z(t0)} .. {format_qst_utc_z(t1)}"
    nw = int(payload.get("pipeline_workers") or 1)
    seg_log = (os.environ.get("GANON_QST_PIPELINE_SEGMENT_LOG") or "").strip().lower()
    if seg_log in ("0", "false", "no", "off"):
        log_seg_start = False
    elif seg_log in ("1", "true", "yes", "all"):
        log_seg_start = True
    else:
        log_seg_start = nw <= 1
    if log_seg_start:
        print(
            f"[SEGMENT] start {chunk_idx + 1}/{segment_total} station={station} channel={channel} span={span}",
            flush=True,
        )

    try:
        sig, fs, _st_req, dur, station, _network, channel = fetch_qst_audio_core(
            t0,
            t1,
            station=station,
            channel=channel,
            source_id=source_id,
            keycloak_url=str(args.qst_keycloak_url),
            client_id=str(args.qst_client_id),
            api_base=str(args.qst_api_base),
            timeout=float(args.qst_timeout),
            secret=secret,
            verbose=False,
        )
    except Exception as exc:
        return ("fail", f"chunk {chunk_idx} UTC {span}: QST ({exc})", chunk_idx)

    preloaded = (sig, fs, t0, dur, station, net_token, channel)

    _tp_cascade_set_last(None)
    capture_logs = bool(payload.get("capture_logs", False))
    run_log = io.StringIO()
    try:
        if capture_logs:
            from contextlib import redirect_stderr, redirect_stdout

            with redirect_stdout(run_log), redirect_stderr(run_log):
                ctx, _timings = load_runtime_context(
                    args,
                    preloaded=preloaded,
                    reuse_configs_templates=reuse,
                )
                candidates = run_detection_pipeline(ctx, args, {})
        else:
            ctx, _timings = load_runtime_context(
                args,
                preloaded=preloaded,
                reuse_configs_templates=reuse,
            )
            candidates = run_detection_pipeline(ctx, args, {})
    except Exception as exc:
        reason = _tp_eval_reason_from_text(run_log.getvalue())
        return (
            "fail",
            f"segment {chunk_idx + 1}/{segment_total} station={station} channel={channel} "
            f"start={format_qst_utc_z(t0)} end={format_qst_utc_z(t1)} status=fail detections=0 reason={reason} "
            f"pipeline_error=({exc})",
            chunk_idx,
        )

    fname: str | None = None
    if wav_dir is not None:
        fname = build_standard_wav_filename_for_save(
            net_token, station, channel, t0, float(ctx.duration_seconds)
        )
        try:
            save_combined_wav(str(wav_dir / fname), ctx.signal, ctx.sample_rate)
        except Exception as exc:
            return ("fail", f"chunk {chunk_idx} UTC {span}: wav ({exc})", chunk_idx)

    fields = {
        "QstChunkIndex": chunk_idx,
        "QstChunkStartUtc": format_qst_utc_z(t0),
        "QstChunkEndUtc": format_qst_utc_z(t1),
    }
    msrc = payload.get("map_source_wav_path")
    if msrc:
        fields["MapSourceWavPath"] = str(msrc)
    if fname is not None:
        fields["SavedWavFilename"] = fname
    hl_map = (str(payload.get("human_label") or "")).strip().upper()
    if hl_map not in ("TP", "FP"):
        hl_map = (str(getattr(args, "qst_human_label", None) or "")).strip().upper()
    if hl_map in ("TP", "FP"):
        fields["HumanLabel"] = hl_map
    stop_one = bool(ctx.detection_config.get("stop_after_first_summary_json", False))
    # Include station/channel (and WAV network token) so different sensors into the same
    # --output-dir do not reuse qstpipe_{chunk}_… stems and overwrite each other's JSONs.
    json_stem = (
        f"qstpipe_{chunk_idx:06d}_{_summary_json_stem_fragment(station)}"
        f"_{_summary_json_stem_fragment(channel)}_{_summary_json_stem_fragment(net_token)}"
    )
    if capture_logs:
        from contextlib import redirect_stderr, redirect_stdout

        with redirect_stdout(run_log), redirect_stderr(run_log):
            write_summary_jsons(
                candidates=candidates,
                output_dir=out_dir,
                start_time=ctx.start_time,
                max_files=1 if stop_one else None,
                full_recording_span=stop_one,
                recording_duration_seconds=float(ctx.duration_seconds),
                extra_json_fields=fields,
                filename_stem_prefix=json_stem,
            )
        tp_line = _tp_cascade_get_last() or _parse_last_tp_cascade_fields(run_log.getvalue()) or {}
        tp_reason = _tp_eval_reason_from_text(run_log.getvalue())
    else:
        write_summary_jsons(
            candidates=candidates,
            output_dir=out_dir,
            start_time=ctx.start_time,
            max_files=1 if stop_one else None,
            full_recording_span=stop_one,
            recording_duration_seconds=float(ctx.duration_seconds),
            extra_json_fields=fields,
            filename_stem_prefix=json_stem,
        )
        tp_line = _tp_cascade_get_last() or {}
        tp_reason = "not_evaluated" if len(candidates) == 0 else "evaluated"
    raw1, thr1 = _tp_model_stage_config(ctx.detection_config, 1)
    raw2, thr2 = _tp_model_stage_config(ctx.detection_config, 2)
    s1_prob = tp_line.get("stage1_prob", "NA")
    s1_thr = tp_line.get("stage1_thr", f"{thr1:.6f}" if raw1 else "NA")
    s1_pass = tp_line.get("stage1_pass", "not_evaluated")
    s2_eval = tp_line.get("stage2_eval", "no")
    s2_prob = tp_line.get("stage2_prob", "NA")
    s2_thr = tp_line.get("stage2_thr", f"{thr2:.6f}" if raw2 else "NA")
    s2_pass = "not_evaluated" if s2_eval != "yes" else ("yes" if tp_line.get("final_pass", "no") == "yes" and s1_pass == "yes" else "no")
    final_pass = tp_line.get("final_pass", "not_evaluated")
    detail = (
        f"segment {chunk_idx + 1}/{segment_total} station={station} channel={channel} "
        f"start={format_qst_utc_z(t0)} end={format_qst_utc_z(t1)} "
        f"stage1_prob={s1_prob} stage1_thr={s1_thr} stage1_pass={s1_pass} "
        f"stage2_eval={s2_eval} stage2_prob={s2_prob} stage2_thr={s2_thr} stage2_pass={s2_pass} "
        f"final_pass={final_pass}"
    )
    return ("ok", detail, chunk_idx)


def run_qst_chunk_pipeline_cli(args: argparse.Namespace) -> int:
    """
    Split a UTC span into fixed segments, fetch each from QST, run detections, write summary JSONs.
    Optionally save per-segment WAV files when ``--qst-pipeline-wav-dir`` is set.
    """
    secret = (os.environ.get("QST_CLIENT_SECRET") or os.environ.get("GANON_QST_CLIENT_SECRET", "")).strip()
    if not secret:
        print(
            "[ERROR] Set QST_CLIENT_SECRET or GANON_QST_CLIENT_SECRET for --qst-chunk-pipeline.",
            file=sys.stderr,
        )
        return 1
    try:
        dc = load_json(args.detection_config)
        print(f"[BATCH] {_tp_cascade_thresholds_text(dc)}")
    except Exception as exc:
        print(f"[BATCH] tp_gate=unknown (could not read detection config: {exc})", file=sys.stderr)

    wav_dir_arg = (str(getattr(args, "qst_pipeline_wav_dir", "") or "")).strip()
    wav_dir: Path | None = Path(wav_dir_arg).expanduser().resolve() if wav_dir_arg else None
    if wav_dir is not None:
        wav_dir.mkdir(parents=True, exist_ok=True)
    out_dir = Path(args.output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    module_root = str(Path(args.module_root).expanduser().resolve())
    if module_root not in sys.path:
        sys.path.insert(0, module_root)
    from template_bank_io import load_template_bank

    main_cfg = load_main_config(args.config)
    det_cfg = load_json(args.detection_config)
    template_bank = load_template_bank(args.template_bank)
    if not template_bank:
        print("[ERROR] Template bank is empty.", file=sys.stderr)
        return 1
    reuse = (main_cfg, det_cfg, template_bank)

    net = getattr(args, "qst_filename_network", None)
    net = (str(net).strip() if net is not None else "") or "UNK"

    map_path_str = (str(getattr(args, "qst_chunk_map_file", None) or "")).strip()
    chunk_sec: float
    if map_path_str:
        map_path = Path(map_path_str).expanduser().resolve()
        try:
            map_rows = read_qst_chunk_map_windows(map_path)
        except Exception as exc:
            print(f"[ERROR] Map file: {exc}", file=sys.stderr)
            return 1
        if not map_rows:
            print("[ERROR] Map file has no data rows.", file=sys.stderr)
            return 1
        t0g = min(r[3] for r in map_rows)
        t1g = max(r[4] for r in map_rows)
        print(f"[BATCH] rows={len(map_rows)} map={map_path}", flush=True)
        chunk_sec = float("nan")
        n_segments = len(map_rows)
        payloads = [
            {
                "chunk_idx": wi,
                "t0": row[3],
                "t1": row[4],
                "args": args,
                "secret": secret,
                "reuse": reuse,
                "wav_dir": wav_dir,
                "out_dir": out_dir,
                "wav_network": net,
                "segment_total": n_segments,
                "qst_station_override": row[1],
                "qst_channel_override": row[2],
                "map_source_wav_path": row[0],
                "human_label": row[5],
            }
            for wi, row in enumerate(map_rows)
        ]
    else:
        t0g = parse_qst_iso_utc(str(args.qst_start_utc))
        t1g = parse_qst_iso_utc(str(args.qst_end_utc))
        chunk_sec = float(getattr(args, "qst_chunk_seconds", 8.0))
        windows = iter_qst_pipeline_windows(t0g, t1g, chunk_sec)
        if not windows:
            print("[ERROR] No pipeline windows (check time span and --qst-chunk-seconds).", file=sys.stderr)
            return 1
        print(
            f"[BATCH] rows={len(windows)} qst_span={format_qst_utc_z(t0g)}..{format_qst_utc_z(t1g)} "
            f"chunk_seconds={chunk_sec:g}",
            flush=True,
        )
        n_segments = len(windows)
        payloads = [
            {
                "chunk_idx": wi,
                "t0": a,
                "t1": b,
                "args": args,
                "secret": secret,
                "reuse": reuse,
                "wav_dir": wav_dir,
                "out_dir": out_dir,
                "wav_network": net,
                "segment_total": n_segments,
                "human_label": "",
            }
            for wi, a, b in windows
        ]

    req_w = int(getattr(args, "qst_pipeline_max_workers", 0) or 0)
    n_workers = qst_pipeline_batch_workers(req_w, n_segments)
    for p in payloads:
        p["capture_logs"] = n_workers <= 1
        p["pipeline_workers"] = n_workers
    wav_mode = f"wav_dir={wav_dir}" if wav_dir is not None else "wav_saving=disabled"
    print(f"[BATCH] output_root={out_dir}", flush=True)
    print(f"[BATCH] workers={n_workers} {wav_mode}", flush=True)
    if n_workers > 1:
        cpu_h = os.cpu_count() or 8
        approx_inner = max(1, cpu_h // max(1, int(n_workers)))
        print(
            f"[BATCH] inner template/detection process pools per segment ≲{approx_inner} "
            f"(CPU≈{cpu_h} / {n_workers} concurrent segments; avoids oversubscription).",
            flush=True,
        )

    n_ok = 0
    n_fail = 0
    prev_outer = os.environ.get("GANON_QST_PIPELINE_OUTER_WORKERS")
    os.environ["GANON_QST_PIPELINE_OUTER_WORKERS"] = str(max(1, int(n_workers)))
    try:
        if n_workers > 1:
            with ThreadPoolExecutor(max_workers=n_workers) as executor:
                future_map = {executor.submit(_run_qst_pipeline_segment, p): p for p in payloads}
                for fut in as_completed(future_map):
                    p = future_map[fut]
                    try:
                        status, detail, _ci = fut.result()
                    except Exception as exc:
                        seg_i = int(p["chunk_idx"]) + 1
                        print(
                            f"[RUN {seg_i}/{n_segments}] status=error internal_exception={exc!r}",
                            file=sys.stderr,
                        )
                        n_fail += 1
                        continue
                    if status == "ok":
                        n_ok += 1
                        print(f"[RUN {int(_ci) + 1}/{n_segments}] {detail}")
                    else:
                        n_fail += 1
                        print(f"[RUN {int(_ci) + 1}/{n_segments}] {detail}", file=sys.stderr)
        else:
            for p in payloads:
                status, detail, _ci = _run_qst_pipeline_segment(p)
                if status == "ok":
                    n_ok += 1
                    print(f"[RUN {int(_ci) + 1}/{n_segments}] {detail}")
                else:
                    n_fail += 1
                    print(f"[RUN {int(_ci) + 1}/{n_segments}] {detail}", file=sys.stderr)
    finally:
        if prev_outer is None:
            os.environ.pop("GANON_QST_PIPELINE_OUTER_WORKERS", None)
        else:
            os.environ["GANON_QST_PIPELINE_OUTER_WORKERS"] = prev_outer

    print(f"[BATCH] done: ok={n_ok} fail={n_fail} (of {n_segments})")
    return 0 if n_fail == 0 else 1


def run_labeled_json_dir_cli(args: argparse.Namespace) -> int:
    """Process TP/FP labeled JSONs: midpoint of StartTime/EndTime, QST ±half-window, run detector, write JSONs."""
    root = Path(str(args.labeled_json_dir)).expanduser().resolve()
    if not root.is_dir():
        print(f"[ERROR] Not a directory: {root}", file=sys.stderr)
        return 1

    secret = (os.environ.get("QST_CLIENT_SECRET") or os.environ.get("GANON_QST_CLIENT_SECRET", "")).strip()
    if not secret:
        print(
            "[ERROR] Set QST_CLIENT_SECRET or GANON_QST_CLIENT_SECRET for --labeled-json-dir.",
            file=sys.stderr,
        )
        return 1

    half_sec = float(getattr(args, "labeled_qst_half_window_seconds", 4.0))
    if half_sec <= 0:
        print("[ERROR] --labeled-qst-half-window-seconds must be > 0", file=sys.stderr)
        return 1
    out_dir = Path(args.output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    paths = sorted(root.glob("*.json"))
    if not paths:
        print(f"[WARN] No *.json files under {root}")
        return 0

    n_ok = 0
    n_skip = 0
    n_fail = 0
    req_workers = int(getattr(args, "labeled_json_max_workers", 0) or 0)
    n_workers = labeled_json_batch_workers(req_workers, len(paths))
    if n_workers > 1:
        print(
            f"[LABELED] parallel: max_workers={n_workers} "
            f"(set --labeled-json-max-workers 1 for sequential; 0 = auto)"
        )
        with ThreadPoolExecutor(max_workers=n_workers) as executor:
            future_map = {
                executor.submit(
                    _run_labeled_json_one_file,
                    jp,
                    args,
                    secret=secret,
                    half_sec=half_sec,
                    out_dir=out_dir,
                ): jp
                for jp in paths
            }
            for fut in as_completed(future_map):
                jp = future_map[fut]
                try:
                    status, detail = fut.result()
                except Exception as exc:
                    _labeled_json_log(f"[FAIL] {jp.name}: unhandled ({exc})")
                    n_fail += 1
                    continue
                if status == "ok":
                    n_ok += 1
                elif status == "skip":
                    _labeled_json_log(f"[SKIP] {detail}")
                    n_skip += 1
                else:
                    _labeled_json_log(f"[FAIL] {detail}")
                    n_fail += 1
    else:
        for jp in paths:
            status, detail = _run_labeled_json_one_file(
                jp,
                args,
                secret=secret,
                half_sec=half_sec,
                out_dir=out_dir,
            )
            if status == "ok":
                n_ok += 1
            elif status == "skip":
                print(f"[SKIP] {detail}")
                n_skip += 1
            else:
                print(f"[FAIL] {detail}")
                n_fail += 1

    print(
        f"[LABELED] done: processed_ok={n_ok} skipped={n_skip} failed={n_fail} output_dir={out_dir}"
    )
    return 0 if n_fail == 0 else 1


# -----------------------------
# Main
# -----------------------------

def run_cli(args: argparse.Namespace) -> int:
    if getattr(args, "labeled_json_dir", None):
        return run_labeled_json_dir_cli(args)
    if getattr(args, "qst_chunk_pipeline", False):
        return run_qst_chunk_pipeline_cli(args)

    total_start = time.perf_counter()
    ctx, timings = load_runtime_context(args)
    candidates = run_detection_pipeline(ctx, args, timings)
    stop_one = bool(ctx.detection_config.get("stop_after_first_summary_json", False))

    hl_cli = getattr(args, "qst_human_label", None) if bool(getattr(args, "qst", False)) else None
    extra_fields: dict[str, Any] | None = {"HumanLabel": hl_cli} if hl_cli else None

    written = write_summary_jsons(
        candidates=candidates,
        output_dir=Path(args.output_dir),
        start_time=ctx.start_time,
        max_files=1 if stop_one else None,
        full_recording_span=stop_one,
        recording_duration_seconds=float(ctx.duration_seconds),
        extra_json_fields=extra_fields,
    )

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
    return 0


class GanonDetector:
    """Warm, reusable GANON detector (production validator backend).

    Loads the GANON config, detection config, and template bank ONCE, then scores
    many clips in-process via ``detect()`` / ``detect_wav()`` -- no subprocess and
    no per-call reload (the TP/FP model -- RandomForest or the HGB cascade -- also
    stays cached across calls). Detection behaviour is identical to the CLI; the
    same config drives both. Set ``GANON_MATCH_DTYPE=float64`` to reproduce the
    original (pre-float32) correlation numerics.

    Example (one-off in a script)::

        det = GanonDetector(config="ganon_config_8.2s.json",
                            detection_config="drone_8.2WAV.json",
                            template_bank="templates_drones_2temps.npz")
        res = det.detect_wav("cand.wav")          # {'fired': bool, 'correlation': .., ...}
        res = det.detect(pcm16, 8000)             # already-in-memory audio
    """

    def __init__(self, *, detection_config: str, template_bank: str,
                 config: str | None = None, module_root: str = ".") -> None:
        mr = str(Path(module_root).expanduser().resolve())
        if mr not in sys.path:
            sys.path.insert(0, mr)
        from data_loader import load_wav_file
        from template_bank_io import load_template_bank
        self._load_wav_file = load_wav_file
        self._module_root = mr
        self._main_cfg = load_main_config(config)
        self._det_cfg = load_json(detection_config)
        self._det_cfg_path = Path(detection_config).expanduser().resolve()
        self._spec_cfg = self._main_cfg.get("spectrogram", {})
        self._template_chunking_cfg = dict(self._main_cfg.get("template_chunking", {}))
        self._template_bank = load_template_bank(template_bank)
        if not self._template_bank:
            raise RuntimeError("Template bank is empty")
        self._paths = {"config": config, "detection_config": detection_config,
                       "template_bank": template_bank}

    def _args(self, output_dir: str, roi_start_utc=None, roi_end_utc=None,
              verbose: bool = False) -> argparse.Namespace:
        # Full defaulted CLI namespace so the (unchanged) run_*_mode helpers work.
        return argparse.Namespace(
            wav=None, wav_dir=None, qst=False, labeled_json_dir=None,
            qst_keycloak_url=None, qst_api_base=None, qst_client_id=None,
            qst_source_id=None, qst_station=None, qst_channel=None,
            qst_start_utc=None, qst_end_utc=None, qst_timeout=120.0,
            template_bank=self._paths["template_bank"],
            detection_config=self._paths["detection_config"],
            config=self._paths["config"], output_dir=output_dir,
            module_root=self._module_root, max_detections_per_template=500,
            max_workers=0, roi_start_utc=roi_start_utc, roi_end_utc=roi_end_utc,
            save_combined_wav=None, save_combined_spectrogram_npz=None,
            save_stitched_spectrogram_npz=None, verbose=verbose,
        )

    def _ctx(self, signal, sample_rate, start_time, duration, station, network,
             channel, roi_start_utc, roi_end_utc) -> "RuntimeContext":
        roi_seconds = compute_time_roi_seconds(
            roi_start_utc=roi_start_utc, roi_end_utc=roi_end_utc,
            data_start_time=start_time if start_time is not None else EPOCH,
            data_duration_seconds=float(duration),
        )
        return RuntimeContext(
            signal=np.asarray(signal), sample_rate=float(sample_rate),
            start_time=start_time if start_time is not None else EPOCH,
            duration_seconds=float(duration), station=station, network=network,
            channel=channel,
            decimation_factor=int(self._spec_cfg.get("default_decimation", 1)),
            window_seconds=float(self._spec_cfg.get("default_window_seconds", 0.25)),
            overlap_percent=float(self._spec_cfg.get("default_overlap_percent", 90)),
            vertical_whiten=bool(self._spec_cfg.get("vertical_whiten", False)),
            horizontal_whiten=bool(self._spec_cfg.get("horizontal_whiten", False)),
            template_chunking_cfg=dict(self._template_chunking_cfg),
            detection_config=self._det_cfg, template_bank=self._template_bank,
            roi_seconds=roi_seconds, source_kind="single_wav", source_wav=None,
            source_wav_dir=None, detection_config_path=self._det_cfg_path,
        )

    def detect(self, signal, sample_rate: int, *, start_time=None, duration=None,
               station: str = "", network: str = "", channel: str = "",
               output_dir: str | None = None, roi_start_utc=None,
               roi_end_utc=None, verbose: bool = False) -> dict:
        """Score one in-memory clip. Returns a dict with ``fired`` (bool),
        ``correlation``, ``prob_tp``, ``n_candidates``, and the raw
        ``candidates``. Writes summary JSONs only if ``output_dir`` is given."""
        signal = np.asarray(signal)
        if duration is None:
            duration = (len(signal) / float(sample_rate)) if sample_rate else 0.0
        ctx = self._ctx(signal, sample_rate, start_time, duration, station,
                        network, channel, roi_start_utc, roi_end_utc)
        args = self._args(output_dir or "", roi_start_utc, roi_end_utc, verbose)
        timings: dict[str, float] = {}
        chunk_mode = bool((ctx.template_chunking_cfg or {}).get("enabled", False))
        candidates = (run_chunked_mode(ctx, args, timings) if chunk_mode
                      else run_full_mode(ctx, args, timings))
        written: list = []
        if output_dir:
            stop_one = bool(ctx.detection_config.get("stop_after_first_summary_json", False))
            written = write_summary_jsons(
                candidates=candidates, output_dir=Path(output_dir),
                start_time=ctx.start_time, max_files=1 if stop_one else None,
            )
        correlation = max((c.correlation for c in candidates), default=0.0)
        prob_tp = next((c.prob_tp for c in candidates if c.prob_tp is not None), None)
        return {"fired": bool(candidates), "n_candidates": len(candidates),
                "correlation": float(correlation), "prob_tp": prob_tp,
                "candidates": candidates, "written": [str(p) for p in written]}

    def detect_wav(self, wav_path: str, *, output_dir: str | None = None,
                   verbose: bool = False) -> dict:
        """Convenience: load a WAV from disk and score it (one-off dev use)."""
        data, fs, start_time, duration = self._load_wav_file(wav_path)
        if data is None:
            raise RuntimeError(f"Failed to load WAV file: {wav_path}")
        meta = parse_standard_wav_filename(wav_path) or {}
        return self.detect(
            np.asarray(data), fs,
            start_time=meta.get("start_time", start_time), duration=duration,
            station=str(meta.get("station", "")), network=str(meta.get("network", "")),
            channel=str(meta.get("channel", "")), output_dir=output_dir, verbose=verbose,
        )


if __name__ == "__main__":
    raise SystemExit(run_cli(parse_args()))
