#!/usr/bin/env python3
"""
FLAC source adapters for ganon_cli_v4.

Both entry points (local file, Redis) decode FLAC and return the SAME 7-tuple
the rest of the pipeline expects, matching fetch_qst_audio_to_signal /
load_wav_file exactly:

    (signal, sample_rate, start_time, duration_seconds, station, network, channel)

Contract the pipeline relies on (see ganon_cli_v4.RuntimeContext):
  * signal           : 1-D float64, mono, peak-normalized to [-1, 1]
  * sample_rate      : float, MUST be TARGET_FS -- the pipeline does NOT resample
                       (default_decimation=1) and the template bank is 8 kHz, so
                       any other rate shifts every frequency bin and breaks matching.
  * start_time       : tz-aware UTC datetime (EPOCH if unknown)
  * duration_seconds : len(signal) / sample_rate
"""
from __future__ import annotations

import io
import os
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np

# Per-burst decode logging floods stdout when many consumers each read the whole
# stream (Navi shards). Off by default; set FLAC_SOURCE_VERBOSE=1 to re-enable.
_VERBOSE = os.environ.get("FLAC_SOURCE_VERBOSE", "") not in ("", "0", "false", "False")

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Must match the template bank / spectrogram config. The pipeline never resamples,
# so this is the one rate everything downstream assumes.
TARGET_FS = 8000


# ---------------------------------------------------------------------------
# Core: bytes -> normalized 8 kHz mono signal
# ---------------------------------------------------------------------------
def decode_flac_bytes(
    raw: bytes,
    *,
    target_fs: int = TARGET_FS,
) -> tuple[np.ndarray, float]:
    """
    Decode FLAC bytes to a mono, peak-normalized, `target_fs` float64 signal.

    Returns (signal, target_fs). Resampling is polyphase (scipy.signal.resample_poly)
    using the exact rational ratio target_fs / native_fs, so no fractional drift.
    """
    try:
        import soundfile as sf  # libsndfile; decodes FLAC natively
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError('Install "soundfile" for FLAC decode (pip install soundfile).') from exc

    # always_2d=False -> mono comes back 1-D; float64 keeps headroom for normalize.
    data, native_fs = sf.read(io.BytesIO(raw), dtype="float64", always_2d=False)
    if data.size == 0:
        raise RuntimeError("FLAC: empty stream")

    # Stereo/multichannel -> mono, same as load_wav_file / fetch_qst_audio_to_signal.
    if data.ndim > 1:
        data = data.mean(axis=1)

    data = _resample_to(data, int(native_fs), int(target_fs))

    # Peak-normalize to [-1, 1] -- identical to the WAV/QST loaders.
    peak = float(np.max(np.abs(data))) if data.size else 0.0
    if peak > 0:
        data = data / peak

    return np.asarray(data, dtype=np.float64), float(target_fs)


def _resample_to(data: np.ndarray, native_fs: int, target_fs: int) -> np.ndarray:
    if native_fs == target_fs:
        return data
    from scipy.signal import resample_poly

    ratio = Fraction(target_fs, native_fs).limit_denominator(1000)
    # up/down are small integers (e.g. 48000->8000 == 1/6); resample_poly applies
    # an anti-alias FIR, so downsampling is safe without a separate filter pass.
    return resample_poly(data, ratio.numerator, ratio.denominator)


# ---------------------------------------------------------------------------
# Entry point 1: local file (testing)
# ---------------------------------------------------------------------------
def flac_file_to_signal(
    flac_path: str | Path,
    *,
    target_fs: int = TARGET_FS,
    parse_filename_fn=None,
) -> tuple[np.ndarray, float, datetime, float, str, str, str]:
    """
    Local FLAC -> pipeline tuple. Reuses ganon_cli_v4.parse_standard_wav_filename
    (pass it as parse_filename_fn) to recover station/network/channel/start_time
    from a standard `NET.STA.CHAN.YYYYMMDD_HHMMSS...` name when present.
    """
    path = Path(flac_path).expanduser()
    if not path.exists():
        raise RuntimeError(f"FLAC file not found: {path}")

    raw = path.read_bytes()
    signal, fs = decode_flac_bytes(raw, target_fs=target_fs)

    meta: dict[str, Any] = {}
    if parse_filename_fn is not None:
        meta = parse_filename_fn(str(path)) or {}
    start_time = meta.get("start_time") or EPOCH
    station = str(meta.get("station", ""))
    network = str(meta.get("network", ""))
    channel = str(meta.get("channel", ""))

    duration = float(len(signal) / fs)
    print(
        f"[FLAC] {path.name}: samples={len(signal)} sample_rate={fs:.3f}Hz "
        f"duration={duration:.3f}s station={station!r}"
    )
    return signal, fs, start_time, duration, station, network, channel


# ---------------------------------------------------------------------------
# Entry point 2: Redis Stream (Azure)
# ---------------------------------------------------------------------------
# The producer (dataplane.py) does XADD with a flat field->value map where the
# FLAC is the native binary value of the b"audio" field and metadata are sibling
# fields. Consumers MUST use a binary-safe client (decode_responses=False); the
# audio field is bytes, every other field is a utf-8 byte string we .decode().
#
# Observed fields:
#   device_id, session_id, seq, sample_rate, codec, captured_ms, lat, lon,
#   site, origin, audio(<raw FLAC bytes>)

def _f(fields: dict, name: str, default: bytes = b"") -> str:
    """Decode one metadata field (bytes -> str), tolerating a missing key."""
    v = fields.get(name.encode(), default)
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return str(v)


def burst_fields_to_signal(
    fields: dict,
    *,
    target_fs: int = TARGET_FS,
) -> tuple[np.ndarray, float, datetime, float, str, str, str]:
    """
    One Redis Stream entry's field map -> the pipeline tuple.

    `fields` is the dict[bytes, bytes] from XREAD/XRANGE (e.g. what consumer.py's
    _to_burst receives). The FLAC's native rate (b"16000" today) is read from the
    stream itself by soundfile; the sample_rate field is only cross-checked.
    """
    raw = fields.get(b"audio")
    if raw is None:
        raise RuntimeError("Redis entry has no b'audio' field")
    if not isinstance(raw, (bytes, bytearray)):
        raise RuntimeError(
            "b'audio' is not bytes -- use a binary-safe client (decode_responses=False)"
        )

    signal, fs = decode_flac_bytes(bytes(raw), target_fs=target_fs)

    # Metadata -> tuple fields. device_id is the natural station id; captured_ms
    # is epoch-millis UTC and drives detection timestamps, so wire it through.
    station = _f(fields, "device_id")
    network = _f(fields, "site")  # carries the site label; not a true SEED network
    channel = _f(fields, "codec")
    captured_ms = _f(fields, "captured_ms")
    if captured_ms.strip().isdigit():
        start_time = datetime.fromtimestamp(int(captured_ms) / 1000.0, tz=timezone.utc)
    else:
        start_time = EPOCH

    # Sanity check: producer-declared rate vs the FLAC header rate (pre-resample).
    declared = _f(fields, "sample_rate")
    if declared.strip().isdigit():
        try:
            import soundfile as sf
            hdr_fs = sf.info(io.BytesIO(bytes(raw))).samplerate
            if int(declared) != int(hdr_fs) and _VERBOSE:
                print(f"[REDIS] WARN sample_rate field {declared} != FLAC header {hdr_fs}")
        except Exception:
            pass

    duration = float(len(signal) / fs)
    if _VERBOSE:
        print(
            f"[REDIS] device={station!r} seq={_f(fields, 'seq')} "
            f"samples={len(signal)} {declared}Hz->{fs:.0f}Hz duration={duration:.3f}s"
        )
    return signal, fs, start_time, duration, station, network, channel


def redis_stream_read_one(
    redis_client,
    stream: str,
    *,
    last_id: str = "$",
    block_ms: int = 5000,
    target_fs: int = TARGET_FS,
) -> tuple[str, tuple] | None:
    """
    Blocking XREAD of a single next entry from `stream`. Returns
    (entry_id, pipeline_tuple) or None on timeout. `redis_client` must be
    binary-safe (redis.from_url(url, decode_responses=False)).

    NOTE on bursts vs the 4.1 s chunk: each entry is ~one capture burst and may
    be shorter than one detection chunk. For continuous detection, accumulate
    consecutive entries (ordered by the `seq` field, grouped by session_id) into
    a rolling buffer and feed the chunker once you have >= one padded window,
    rather than running the detector per burst. See stitch note in README.
    """
    resp = redis_client.xread({stream: last_id}, count=1, block=block_ms)
    if not resp:
        return None
    _stream_key, entries = resp[0]
    entry_id, fields = entries[0]
    eid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
    return eid, burst_fields_to_signal(fields, target_fs=target_fs)


# ---------------------------------------------------------------------------
# Production: per-session burst accumulator -> continuous chunk-aligned signal
# ---------------------------------------------------------------------------
# Each XADD entry is ~one capture burst (~6 s at 16 kHz), shorter than one
# detection run wants. This buffers bursts per session_id, orders them by `seq`,
# stitches them into a continuous 8 kHz signal on a real (captured_ms) timeline,
# and emits fixed, chunk-aligned segments so detections aren't split at burst
# boundaries. Each emitted segment is the same 7-tuple every other source returns.


def _chunk_aligned_seconds(emit_seconds: float, chunk_seconds: float) -> float:
    """Round emit window up to a whole number of detection chunks (>= 1 chunk)."""
    if chunk_seconds <= 0:
        return max(emit_seconds, 0.0)
    n = max(1, int(round(emit_seconds / chunk_seconds + 0.5 - 1e-9)))
    return n * chunk_seconds


class _Session:
    __slots__ = ("buf", "buf_start_ms", "next_seq", "pending", "station", "network", "channel")

    def __init__(self) -> None:
        self.buf = np.zeros(0, dtype=np.float64)
        self.buf_start_ms: float | None = None
        self.next_seq: int | None = None
        self.pending: dict[int, tuple[np.ndarray, float]] = {}
        self.station = ""
        self.network = ""
        self.channel = ""


class BurstAccumulator:
    """
    Stitch per-session FLAC bursts into continuous, chunk-aligned 8 kHz segments.

    Usage:
        acc = BurstAccumulator()
        for fields in stream_of_entries:
            for seg in acc.add(fields):      # seg == pipeline 7-tuple
                run_detector(seg)
        for seg in acc.flush_all():          # drain partial buffers at shutdown
            run_detector(seg)

    Ordering: bursts may arrive out of order; they're held in `pending` and
    released only in contiguous `seq` order. A missing seq stalls that session
    until it arrives (or the session is flushed).

    Gaps: if a burst's captured_ms implies a silent gap from the buffer tail,
    up to `max_gap_seconds` is zero-filled to keep the detection timeline honest
    (the pipeline already whitens long zero runs). A larger gap flushes the
    current buffer and starts a fresh one, so we never accumulate huge zero spans.
    """

    def __init__(
        self,
        *,
        target_fs: int = TARGET_FS,
        emit_seconds: float = 30.0,
        chunk_seconds: float = 4.1,
        max_gap_seconds: float = 5.0,
    ) -> None:
        self.target_fs = int(target_fs)
        self.emit_samples = int(round(_chunk_aligned_seconds(emit_seconds, chunk_seconds) * target_fs))
        self.max_gap_samples = int(round(max_gap_seconds * target_fs))
        self._sessions: dict[str, _Session] = {}

    def add(self, fields: dict) -> list[tuple]:
        """Ingest one stream entry; return any segments that became ready."""
        signal, _fs, _start, _dur, station, network, channel = burst_fields_to_signal(
            fields, target_fs=self.target_fs
        )
        sid = _f(fields, "session_id") or _f(fields, "device_id") or "default"
        seq_s = _f(fields, "seq")
        seq = int(seq_s) if seq_s.strip().lstrip("-").isdigit() else 0
        cap_s = _f(fields, "captured_ms")
        captured_ms = float(cap_s) if cap_s.strip().isdigit() else 0.0

        sess = self._sessions.get(sid)
        if sess is None:
            sess = self._sessions[sid] = _Session()
        sess.station, sess.network, sess.channel = station, network, channel
        sess.pending[seq] = (signal, captured_ms)
        if sess.next_seq is None:
            sess.next_seq = min(sess.pending)

        emitted: list[tuple] = []
        # Release every contiguous burst we now have.
        while sess.next_seq in sess.pending:
            sig, cap_ms = sess.pending.pop(sess.next_seq)
            sess.next_seq += 1
            emitted.extend(self._append_and_emit(sess, sig, cap_ms))
        return emitted

    def _append_and_emit(self, sess: _Session, sig: np.ndarray, cap_ms: float) -> list[tuple]:
        if sess.buf_start_ms is None or sess.buf.size == 0:
            sess.buf = np.ascontiguousarray(sig, dtype=np.float64)
            sess.buf_start_ms = cap_ms
        else:
            tail_ms = sess.buf_start_ms + (sess.buf.size / self.target_fs) * 1000.0
            gap_samples = int(round((cap_ms - tail_ms) / 1000.0 * self.target_fs))
            out: list[tuple] = []
            if gap_samples > self.max_gap_samples:
                # Discontinuity too large: emit what we have, restart timeline.
                out = self._drain(sess, final=True)
                sess.buf = np.ascontiguousarray(sig, dtype=np.float64)
                sess.buf_start_ms = cap_ms
                return out + self._drain(sess, final=False)
            if gap_samples > 0:
                sess.buf = np.concatenate([sess.buf, np.zeros(gap_samples, dtype=np.float64), sig])
            else:
                # gap_samples <= 0: contiguous (ignore sub-sample overlap).
                sess.buf = np.concatenate([sess.buf, sig])
        return self._drain(sess, final=False)

    def _drain(self, sess: _Session, *, final: bool) -> list[tuple]:
        emitted: list[tuple] = []
        # Emit full segments while we have enough; on flush, emit the remainder too.
        while sess.buf.size >= self.emit_samples or (final and sess.buf.size > 0):
            take = self.emit_samples if sess.buf.size >= self.emit_samples else sess.buf.size
            seg = sess.buf[:take]
            seg_start_ms = sess.buf_start_ms or 0.0
            start_time = (
                datetime.fromtimestamp(seg_start_ms / 1000.0, tz=timezone.utc)
                if seg_start_ms > 0
                else EPOCH
            )
            duration = take / self.target_fs
            emitted.append(
                (np.ascontiguousarray(seg), float(self.target_fs), start_time,
                 float(duration), sess.station, sess.network, sess.channel)
            )
            sess.buf = sess.buf[take:]
            sess.buf_start_ms = seg_start_ms + (take / self.target_fs) * 1000.0
            if final and sess.buf.size == 0:
                break
        return emitted

    def flush(self, session_id: str) -> list[tuple]:
        """Emit and clear any buffered remainder for one session."""
        sess = self._sessions.pop(session_id, None)
        if sess is None:
            return []
        return self._drain(sess, final=True)

    def flush_all(self) -> list[tuple]:
        """Emit and clear remainders for every session (call at shutdown)."""
        out: list[tuple] = []
        for sid in list(self._sessions):
            out.extend(self.flush(sid))
        return out


def iter_redis_segments(
    redis_client,
    stream: str,
    *,
    last_id: str = "$",
    block_ms: int = 5000,
    target_fs: int = TARGET_FS,
    emit_seconds: float = 30.0,
    chunk_seconds: float = 4.1,
):
    """
    Generator: blocking XREAD loop -> continuous chunk-aligned pipeline tuples.

    Yields the same 7-tuple as every other source. Runs until the caller stops
    iterating; on a read timeout it does NOT flush (partial buffers persist), so
    a slow stream won't emit short tail segments mid-session. Call the underlying
    accumulator's flush_all() on shutdown if you need the final remainder.
    """
    acc = BurstAccumulator(
        target_fs=target_fs, emit_seconds=emit_seconds, chunk_seconds=chunk_seconds
    )
    cursor = last_id
    while True:
        resp = redis_client.xread({stream: cursor}, count=16, block=block_ms)
        if not resp:
            continue
        _stream_key, entries = resp[0]
        for entry_id, fields in entries:
            cursor = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
            for seg in acc.add(fields):
                yield seg
