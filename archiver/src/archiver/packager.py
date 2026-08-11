"""Package a device's hour of bursts into a single FLAC blob + manifest.

Each stream entry is one 5-second FLAC burst. We decode them, concatenate the
PCM in capture order, and re-encode a single hourly FLAC. A sidecar JSON
manifest records exactly which bursts went in (seq, timestamp, samples) so the
hourly file is auditable and gaps are visible.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
from dataclasses import dataclass, field
from fractions import Fraction

import numpy as np
import soundfile as sf

log = logging.getLogger("archiver.packager")

log = logging.getLogger("archiver.packager")


_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SEMANTIC_FIELDS = ("interval_key", "pcm_sha256", "burst_id")
_PUBLIC_BURST_FIELDS = ("seq", "captured_ms", "samples", "flac_bytes")
DEFAULT_MAX_ARCHIVE_PCM_BYTES = 256 * 1024 * 1024
_OPERATIONAL_PROVENANCE_FIELDS = {
    "source_id", "source_ids", "sources", "interval_key", "pcm_sha256", "burst_id",
}


class SemanticBurstIdentityError(ValueError):
    """A producer supplied an incomplete or unverifiable semantic identity."""


class SemanticBurstConflict(SemanticBurstIdentityError):
    """One semantic interval/burst identity names different PCM audio."""


class DecodedPcmLimitExceeded(SemanticBurstIdentityError):
    """A canonical partition would exceed its bounded decoded-PCM budget."""


@dataclass
class Burst:
    device_id: str
    origin: str
    seq: int
    captured_ms: int
    sample_rate: int
    site: str
    flac: bytes
    codec: str = "flac"
    # Durable producer identities used by bulk/backfill paths. They are strictly
    # operational: outbox/ledger code may use them for retry idempotency, but the
    # canonical reader-facing manifest never exposes them. ``source_id`` is an
    # opaque immutable object identity (and therefore is not required to be a
    # content hash); the semantic identity is the all-or-nothing trio below.
    source_id: str = ""
    # All repacked/renamed source objects that converged on this semantic burst.
    # Redis producers send singular source_id; durable outbox recovery can restore
    # a union accumulated while one deterministic audio object was reused.
    source_ids: tuple[str, ...] = ()
    interval_key: str = ""
    pcm_sha256: str = ""
    burst_id: str = ""
    # Additive exact capture timeline. These are content-alignment coordinates,
    # not operational provenance: later archive generations need them to prove
    # sample containment when millisecond metadata is lossy (for example 44.1k).
    epoch_start_sample: int | None = None
    timebase_hz: int | None = None
    # Trusted durability routing is orthogonal to origin, ring, and archive
    # overlap identity.  The consumer normalizes it through routing.py; these
    # raw fields are retained on the Burst only long enough to make that
    # fail-safe decision before any outbox ACK.
    archive_mode: str = "stream"
    source_alias: str = ""
    source_sha256: str = ""
    # The audio_bursts stream entry id — the join key for the voice verdict. The
    # voice gate (voice_filter) runs as a PARALLEL consumer of audio_bursts (not
    # in series ahead of the detector) and writes its per-burst verdict to a
    # Redis side-channel keyed by this same msg_id. The archiver looks it up at
    # FLUSH time (the gate has long since scored — ms vs the hourly+grace hold)
    # and populates is_voice/voice_score below. See consumer.fetch_voice_verdicts
    # and main._apply_voice_verdicts.
    msg_id: bytes | None = None
    # Which Redis stream this burst was read from — the ack must go back to that
    # stream's group PEL. Blank = the main burst ring.
    src_stream: str = ""
    # Voice gate TAGS (doesn't strip). The archiver strips a voice burst only if
    # no confirmed detection lands within the suppression window — see
    # main._strip_voice. Defaults are PII-safe-neutral until the verdict join
    # fills them; a burst with NO verdict at flush is treated as voice (fail-closed).
    is_voice: bool = False
    voice_score: float = 0.0
    # Durable-outbox blob name (set when OUTBOX_ENABLED and the burst was persisted
    # before ack). The flush deletes it once the hour is archived. "" = no outbox.
    outbox_name: str = ""
    # Landing path this burst was decoded from. Echoed back on flush so the
    # source zip is deleted exactly when its audio is durably archived. Empty
    # means "do not signal" (unbinned, or a zip that yielded several bursts).
    source_blob: str = ""
    # Pre-vetted segment (edge-detection event audio from the audio_segments
    # ring). It is already-detected drone audio, NOT a candidate, so it skips the
    # whole voice-verdict join + strip and is archived verbatim. Bursts from this
    # ring are acked to it, not to audio_bursts (see StreamConsumer.ack).
    bypass_voice: bool = False


@dataclass
class HourBucket:
    device_id: str
    origin: str
    hour_key: str  # "YYYY/MM/DD/HH" (UTC)
    opened_monotonic: float
    bucket_start: int = 0  # epoch seconds of the window start
    sample_rate: int = 0
    site: str = ""
    # Whole bucket is pre-vetted segment audio (all its bursts came from the
    # audio_segments ring) — skip voice logic + ack to the segments stream.
    bypass_voice: bool = False
    # Redis stream all this bucket's ids belong to (part of the batcher key),
    # so the flush acks to the right group.
    src_stream: str = ""
    # Operational SOH query coverage. Blob-source voice policy may omit leading
    # audio while SOH from that part of the source hour still belongs in the
    # canonical manifest. These bounds never become reader-facing fields.
    soh_window_first_captured_ms: int | None = None
    soh_window_last_captured_ms: int | None = None
    bursts: list[Burst] = field(default_factory=list)
    msg_ids: list[bytes] = field(default_factory=list)  # stream ids to ack on flush
    # Outbox blob names for EVERY burst added (kept or later voice-stripped), so the
    # flush deletes them all once the hour is durably archived.
    outbox_names: list[str] = field(default_factory=list)
    # Landing zips whose audio is fully represented in this bucket.
    source_blobs: list[str] = field(default_factory=list)
    # Stream ids already in this bucket — the dedup guard. The reclaim can
    # re-deliver an entry that is still pending in a not-yet-flushed bucket;
    # without this it would be decoded and concatenated again, inflating the
    # hour. Belt-and-braces to main._reclaim's idle threshold (the primary guard).
    seen_ids: set[bytes] = field(default_factory=set)

    def add(self, b: Burst, msg_id: bytes | None = None) -> None:
        if msg_id is not None and msg_id in self.seen_ids:
            return  # already archived this stream entry (reclaim re-delivery) — no duplicate
        if not self.sample_rate:
            self.sample_rate = b.sample_rate
            self.site = b.site
        self.bursts.append(b)
        if b.outbox_name:
            self.outbox_names.append(b.outbox_name)
        if b.source_blob:
            self.source_blobs.append(b.source_blob)
        if msg_id is not None:
            self.seen_ids.add(msg_id)
            self.msg_ids.append(msg_id)


# Raw-PCM codecs the phone falls back to when MediaCodec FLAC is unavailable.
_RAW_PCM_CODECS = {"", "pcm16", "pcm", "raw", "s16le"}


def _check_pcm_budget(size: int, limit: int | None, *, label: str) -> None:
    if limit is not None and size > limit:
        raise DecodedPcmLimitExceeded(
            f"{label} requires {size} decoded PCM bytes; limit is {limit}"
        )


def _decode(
    audio: bytes,
    codec: str = "flac",
    sample_rate_hint: int | None = None,
    *,
    max_pcm_bytes: int | None = None,
) -> np.ndarray:
    """Decode a burst to int16 mono PCM, codec-aware and tolerant of the phones'
    FLAC. Mirrors the detector/AST decoder: raw PCM is read directly; FLAC is
    block-read (so we don't trust the MediaCodec STREAMINFO frame count, which
    breaks a naive sf.read -> "array is too big"), with an ffmpeg (PyAV)
    fallback for anything soundfile still can't read."""
    codec = (codec or "flac").lower()
    if codec in _RAW_PCM_CODECS:
        pcm = np.frombuffer(audio, dtype="<i2")
        _check_pcm_budget(pcm.nbytes, max_pcm_bytes, label="raw audio")
        return pcm
    try:
        with sf.SoundFile(io.BytesIO(audio)) as snd:
            blocks = []
            decoded_bytes = 0
            while True:
                block = snd.read(frames=65536, dtype="int16", always_2d=False)
                if len(block) == 0:
                    break
                decoded_bytes += int(block.nbytes)
                _check_pcm_budget(
                    decoded_bytes, max_pcm_bytes, label="soundfile audio"
                )
                blocks.append(block)
        return np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.int16)
    except DecodedPcmLimitExceeded:
        # A resource-bound rejection must not fall through to the PyAV fallback
        # and allocate the same hostile/oversized stream a second time.
        raise
    except Exception:
        return _decode_with_ffmpeg(audio, max_pcm_bytes=max_pcm_bytes)


def _decode_with_ffmpeg(
    blob: bytes, *, max_pcm_bytes: int | None = None
) -> np.ndarray:
    import av  # lazy: only phone-sourced FLAC needs this

    with av.open(io.BytesIO(blob)) as container:
        stream = container.streams.audio[0]
        sr = stream.codec_context.sample_rate or 16000
        resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=sr)
        chunks = []
        decoded_bytes = 0
        for frame in container.decode(stream):
            for rframe in resampler.resample(frame):
                chunk = rframe.to_ndarray().reshape(-1)
                decoded_bytes += int(chunk.nbytes)
                _check_pcm_budget(
                    decoded_bytes, max_pcm_bytes, label="ffmpeg audio"
                )
                chunks.append(chunk)
    if not chunks:
        return np.zeros(0, dtype=np.int16)
    pcm = np.concatenate(chunks)
    if pcm.dtype != np.int16:
        pcm = pcm.astype(np.int16)
    _check_pcm_budget(pcm.nbytes, max_pcm_bytes, label="ffmpeg audio")
    return pcm


def pcm_sha256(pcm: np.ndarray) -> str:
    """SHA-256 of canonical little-endian mono PCM16 bytes."""
    canonical = np.asarray(pcm, dtype="<i2").reshape(-1)
    return hashlib.sha256(canonical.tobytes()).hexdigest()


def semantic_identity(entry: dict) -> tuple[str, str, str] | None:
    """Return the operational semantic identity, or ``None`` when absent.

    ``source_id`` is deliberately not part of this contract. Blob generations
    use opaque identities such as ``account/container/name@etag``; a source id
    by itself must remain a valid legacy/universal-stream event. The semantic
    trio is still all-or-nothing and content-verifiable when supplied.
    """
    values = {name: str(entry.get(name) or "") for name in _SEMANTIC_FIELDS}
    present = [name for name, value in values.items() if value]
    if not present:
        return None
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise SemanticBurstIdentityError(
            "partial semantic burst identity; missing " + ", ".join(missing)
        )
    normalized = {name: value.lower() for name, value in values.items()}
    for name, value in normalized.items():
        if not _SHA256_RE.fullmatch(value):
            raise SemanticBurstIdentityError(f"invalid {name}: expected 64 hex characters")
    expected_burst_id = hashlib.sha256(
        f"{normalized['interval_key']}|{normalized['pcm_sha256']}".encode()
    ).hexdigest()
    if normalized["burst_id"] != expected_burst_id:
        raise SemanticBurstIdentityError(
            "invalid burst_id: does not match sha256(interval_key|pcm_sha256)"
        )
    entry.update(normalized)
    return (
        normalized["interval_key"], normalized["pcm_sha256"],
        normalized["burst_id"],
    )


def _validate_pcm(entry: dict, pcm: np.ndarray) -> None:
    identity = semantic_identity(entry)
    if identity is None:
        return
    _, expected, burst_id = identity
    actual = pcm_sha256(pcm)
    if actual != expected:
        raise SemanticBurstIdentityError(
            f"PCM hash mismatch for burst {burst_id!r}: expected {expected}, got {actual}"
        )


def _entry_for_burst(burst: Burst, pcm: np.ndarray) -> dict:
    # Validate any operational semantic claim before discarding it at the
    # publication boundary. Operational provenance and exact sample coordinates
    # stay in the outbox/source ledger; the established reader-facing manifest
    # keeps its exact four-field burst schema.
    _validate_pcm({
        "interval_key": burst.interval_key,
        "pcm_sha256": burst.pcm_sha256,
        "burst_id": burst.burst_id,
    }, pcm)
    entry = {
        "seq": burst.seq,
        "captured_ms": burst.captured_ms,
        "samples": int(len(pcm)),
        "flac_bytes": len(burst.flac),
    }
    timeline_present = (burst.epoch_start_sample is not None,
                        burst.timebase_hz is not None)
    if any(timeline_present) and not all(timeline_present):
        raise SemanticBurstIdentityError(
            "partial exact timeline; epoch_start_sample and timebase_hz are both required"
        )
    if all(timeline_present):
        epoch_start_sample = int(burst.epoch_start_sample)
        timebase_hz = int(burst.timebase_hz)
        if timebase_hz <= 0 or timebase_hz != int(burst.sample_rate):
            raise SemanticBurstIdentityError(
                "exact timeline timebase_hz must equal the positive sample_rate"
            )
    return entry


@dataclass
class _Segment:
    entry: dict
    pcm: np.ndarray
    sample_rate: int
    epoch_start_sample: int | None = None
    timebase_hz: int | None = None


def _semantic_conflict(kind: str, key: str, old_hash: str, new_hash: str) -> None:
    raise SemanticBurstConflict(
        f"semantic {kind} conflict for {key!r}: {old_hash} != {new_hash}"
    )


def _timeline_coordinates(segment: _Segment) -> tuple[int, int] | None:
    raw_epoch = segment.epoch_start_sample
    raw_timebase = segment.timebase_hz
    present = (raw_epoch not in (None, ""), raw_timebase not in (None, ""))
    if any(present) and not all(present):
        raise SemanticBurstIdentityError(
            "partial exact timeline; epoch_start_sample and timebase_hz are both required"
        )
    if not any(present):
        return None
    try:
        epoch_start_sample = int(raw_epoch)
        timebase_hz = int(raw_timebase)
    except (TypeError, ValueError) as exc:
        raise SemanticBurstIdentityError("invalid exact timeline coordinates") from exc
    if timebase_hz <= 0 or timebase_hz != int(segment.sample_rate):
        raise SemanticBurstIdentityError(
            "exact timeline timebase_hz must equal the positive sample_rate"
        )
    return epoch_start_sample, timebase_hz


def _alignment_key(segment: _Segment) -> tuple | None:
    """Canonical interval coordinates inside one device/hour bucket."""
    try:
        captured_ms = int(segment.entry.get("captured_ms"))
        samples = int(segment.entry.get("samples"))
        sample_rate = int(segment.sample_rate)
    except (TypeError, ValueError):
        return None
    if samples <= 0 or sample_rate <= 0:
        return None
    timeline = _timeline_coordinates(segment)
    if timeline is not None:
        return ("epoch-sample", timeline[0], timeline[1], samples)
    return ("captured-ms", captured_ms, sample_rate, samples)


def _sample_range(segment: _Segment) -> tuple[Fraction, Fraction] | None:
    aligned = _alignment_key(segment)
    if aligned is None:
        return None
    try:
        samples = int(segment.entry.get("samples"))
        sample_rate = int(segment.sample_rate)
    except (TypeError, ValueError):
        return None
    timeline = _timeline_coordinates(segment)
    if timeline is not None:
        start = Fraction(timeline[0], timeline[1])
    else:
        try:
            captured_ms = int(segment.entry.get("captured_ms"))
        except (TypeError, ValueError):
            return None
        start = Fraction(captured_ms, 1000)
    return start, start + Fraction(samples, sample_rate)


def _actual_hash(segment: _Segment) -> str:
    return pcm_sha256(segment.pcm)


def _overlaps(left: _Segment, right: _Segment) -> bool:
    left_range = _sample_range(left)
    right_range = _sample_range(right)
    if left_range is None or right_range is None:
        return False
    return max(left_range[0], right_range[0]) < min(left_range[1], right_range[1])


def _strictly_contains(outer: _Segment, inner: _Segment) -> bool:
    outer_range = _sample_range(outer)
    inner_range = _sample_range(inner)
    if outer_range is None or inner_range is None or outer_range == inner_range:
        return False
    return outer_range[0] <= inner_range[0] and inner_range[1] <= outer_range[1]


def _validate_contained_pcm(outer: _Segment, inner: _Segment) -> None:
    """Prove ``inner`` is an exact sample slice of ``outer`` or fail closed."""
    if outer.sample_rate != inner.sample_rate:
        raise SemanticBurstConflict(
            "semantic contained overlap conflict: sample rates differ"
        )
    outer_range = _sample_range(outer)
    inner_range = _sample_range(inner)
    assert outer_range is not None and inner_range is not None
    offset = (inner_range[0] - outer_range[0]) * outer.sample_rate
    if offset.denominator != 1:
        raise SemanticBurstConflict(
            "semantic contained overlap conflict: boundary is not sample-aligned"
        )
    start = int(offset)
    end = start + len(inner.pcm)
    if start < 0 or end > len(outer.pcm):
        raise SemanticBurstConflict(
            "semantic contained overlap conflict: sample range exceeds container"
        )
    if not np.array_equal(inner.pcm, outer.pcm[start:end]):
        raise SemanticBurstConflict(
            "semantic contained overlap conflict: PCM does not match containing slice"
        )


def _producer_overlap_devices() -> set[str]:
    """Devices whose PRODUCER mis-stamps an otherwise contiguous frame.

    Opt-in per device, because absorbing an overlap is a correction to declared
    time and must never be applied fleet-wide by accident.
    """
    raw = os.environ.get("ARCHIVER_PRODUCER_OVERLAP_DEVICES", "")
    return {d.strip().upper() for d in raw.split(",") if d.strip()}


def _producer_overlap_max_ms() -> int:
    try:
        return int(os.environ.get("ARCHIVER_PRODUCER_OVERLAP_MAX_MS", "128"))
    except (TypeError, ValueError):
        return 128


def absorb_producer_overlap(segments: list[_Segment], device_id: str) -> int:
    """Snap a mis-stamped burst forward so it ABUTS its predecessor.

    SH010 (and its Shaw siblings) capture 4.096 s frames -- 32768 samples at
    8 kHz, 65536 at 16 kHz -- and the fleet normally stamps them 4.096 s apart,
    so frames abut exactly. SH010 intermittently stamps one 4.000 s after its
    predecessor while still carrying 4.096 s of audio, so the pair overlaps by
    96 ms and package() fails closed. That single burst, and every other burst
    in its bucket, then never archives.

    The overlap is NOT duplicated audio: across 400 consecutive quarantined
    pairs, ZERO were byte-identical and correlation stayed near zero even on the
    loudest segments. Trimming would therefore DESTROY unique audio. What is
    wrong is the declared start, not the samples -- so this moves the start and
    keeps every sample.

    Only overlaps within ``ARCHIVER_PRODUCER_OVERLAP_MAX_MS`` are absorbed, and
    only for devices explicitly listed. Anything larger, or any unlisted device,
    still fails closed: this is a targeted correction for a known producer
    defect, not a general licence to reconcile conflicting audio.

    Returns the number of segments adjusted.
    """
    if device_id.upper() not in _producer_overlap_devices():
        return 0
    max_ms = _producer_overlap_max_ms()
    adjusted = 0
    ordered = sorted(segments, key=lambda s: (_sample_range(s) or (Fraction(0), Fraction(0)))[0])
    prev_end: Fraction | None = None
    # Mis-stamps come in RUNS, and each correction pushes the timeline forward,
    # so by the original stamps the next frame looks 2x, then 3x overdue. Capping
    # the CUMULATIVE shift would therefore abandon a run after one or two frames
    # and fail the bucket anyway -- which is exactly what happened in production:
    # "10 burst(s) re-stamped" followed by a range-overlap conflict on the same
    # window. The tolerance belongs on the PER-FRAME discrepancy, so `carry`
    # tracks how far the run has already been advanced and is excluded from it.
    carry = Fraction(0)
    for segment in ordered:
        rng = _sample_range(segment)
        if rng is None:
            continue
        start, end = rng
        start += carry
        end += carry
        if prev_end is not None and start < prev_end:
            step_ms = float(prev_end - start) * 1000
            if step_ms > max_ms:
                prev_end = max(prev_end, end)
                continue           # too large to be this defect; fail closed later
            shift = prev_end - start
            carry += shift
            timeline = _timeline_coordinates(segment)
            if timeline is not None:
                # Exact timeline: move epoch_start_sample by the shift, keeping
                # the same timebase so the range stays sample-aligned.
                epoch, timebase = timeline
                # `epoch` is the ORIGINAL stamp, so the correction to apply is the
                # run's ACCUMULATED offset, not just this frame's step.
                delta = carry * timebase
                if delta.denominator != 1:
                    prev_end = max(prev_end, end)
                    continue       # not sample-aligned; leave it to fail closed
                segment.epoch_start_sample = epoch + int(delta)  # includes run carry
                segment.entry["epoch_start_sample"] = segment.epoch_start_sample
            else:
                segment.entry["captured_ms"] = int(
                    round(float(Fraction(int(segment.entry["captured_ms"]), 1)
                                + carry * 1000)))
            adjusted += 1
            end = end + shift
        prev_end = end if prev_end is None else max(prev_end, end)
    return adjusted


def _producer_frame_ms() -> dict[str, int]:
    """device -> the frame duration its TIMESTAMP GRID assumes, in ms.

    ``ARCHIVER_PRODUCER_FRAME_MS="SH010:4000"``. Empty by default, so no device
    is trimmed unless named.
    """
    out: dict[str, int] = {}
    for item in os.environ.get("ARCHIVER_PRODUCER_FRAME_MS", "").split(","):
        if ":" not in item:
            continue
        dev, _, ms = item.partition(":")
        try:
            out[dev.strip().upper()] = int(ms)
        except (TypeError, ValueError):
            continue
    return out


def trim_frames_to_grid(segments: list[_Segment], device_id: str) -> tuple[int, int]:
    """Truncate each frame to the duration its own timestamp grid allots.

    SH010 delivers 32768 samples -- 4.096s at 8kHz -- but intermittently stamps
    frames 4.000s apart. The pair then claims the same 96ms, package() fails
    closed, and the ENTIRE bucket is lost, not just the offending frame.

    Trimming to grid x rate samples (4.000s -> 32000) puts every frame flush on
    the stamp grid, so an overlap becomes arithmetically impossible. Chosen over
    re-stamping frames to abut: that keeps every sample but must carry a running
    offset across a run of mis-stamps, and got exactly that wrong in production
    (10 frames corrected, bucket still lost). A fixed truncation has no state and
    no failure mode.

    DELIBERATELY LOSSY: 768 of 32768 samples, 2.34% of this device's audio,
    roughly 84 seconds per hour. That is the price of an archive that cannot be
    blocked by producer clock behaviour. The real fix is the producer stamping
    frames on the cadence it actually emits.

    Trimming invalidates the producer's PCM hash, so the semantic identity is
    RECOMPUTED over the trimmed audio. The integrity check therefore becomes
    archive-internal for this device rather than end-to-end from the producer --
    an accepted, logged consequence, confined to devices explicitly named.

    Only ever trims DOWN: a frame already at or under the grid is untouched, so a
    device that starts behaving correctly immediately stops losing anything.

    Returns (frames_trimmed, samples_dropped).
    """
    grid_ms = _producer_frame_ms().get(device_id.upper())
    if not grid_ms:
        return (0, 0)
    trimmed = dropped = 0
    for segment in segments:
        keep = int(grid_ms * segment.sample_rate / 1000)
        extra = len(segment.pcm) - keep
        if extra <= 0:
            continue                       # already on-grid; never pad
        segment.pcm = segment.pcm[:keep]
        entry = segment.entry
        entry["samples"] = keep
        if entry.get("pcm_sha256"):
            # Re-derive identity over what we actually kept, so the entry stays
            # self-consistent; interval_key is the producer's and is preserved.
            new_hash = pcm_sha256(segment.pcm)
            entry["pcm_sha256"] = new_hash
            if entry.get("interval_key"):
                entry["burst_id"] = hashlib.sha256(
                    f"{entry['interval_key']}|{new_hash}".encode()).hexdigest()
        trimmed += 1
        dropped += extra
    return (trimmed, dropped)


def _dedupe_segments(segments: list[_Segment]) -> list[_Segment]:
    """Reconcile overlaps solely from canonical alignment and decoded PCM.

    Operational producer identities intentionally do not survive in manifests,
    so retry safety cannot depend on them. Exact aligned intervals dedupe only
    when their decoded PCM agrees. A strictly contained interval can be removed
    only when it is a sample-aligned, byte-for-byte PCM slice of the containing
    interval. Every other overlap fails closed instead of duplicating or
    overwriting audio. Equal PCM at unrelated non-overlapping times is retained.
    """
    unique: list[_Segment] = []
    for segment in segments:
        if _sample_range(segment) is None:
            raise SemanticBurstIdentityError(
                f"burst has no valid sample range: {segment.entry!r}"
            )
        duplicate = False
        contained_by: _Segment | None = None
        contains: list[_Segment] = []
        for prior in list(unique):
            if _sample_range(segment) == _sample_range(prior):
                old_hash = _actual_hash(prior)
                new_hash = _actual_hash(segment)
                if old_hash != new_hash:
                    _semantic_conflict(
                        "aligned interval", repr(_alignment_key(segment)),
                        old_hash, new_hash,
                    )
                duplicate = True
                break
            if _overlaps(segment, prior):
                if _strictly_contains(prior, segment):
                    _validate_contained_pcm(prior, segment)
                    contained_by = prior
                    break
                if _strictly_contains(segment, prior):
                    _validate_contained_pcm(segment, prior)
                    contains.append(prior)
                    continue
                raise SemanticBurstConflict(
                    "range overlap conflict: "
                    f"{_sample_range(prior)!r} overlaps {_sample_range(segment)!r}"
                )
        if duplicate or contained_by is not None:
            continue
        if contains:
            for prior in contains:
                unique.remove(prior)
        unique.append(segment)
    return unique


def _sort_key(segment: _Segment) -> tuple:
    entry = segment.entry
    sample_range = _sample_range(segment)
    return (
        sample_range[0] if sample_range is not None else Fraction(
            int(entry.get("captured_ms") or 0), 1000),
        int(entry.get("seq") or 0),
        int(entry.get("samples") or 0),
    )


def _segments_from_archive(
    flac: bytes,
    manifest: dict,
    sample_rate: int,
    *,
    max_pcm_bytes: int = DEFAULT_MAX_ARCHIVE_PCM_BYTES,
) -> list[_Segment]:
    pcm = _decode(
        flac, "flac", sample_rate, max_pcm_bytes=max_pcm_bytes
    )
    out: list[_Segment] = []
    off = 0
    for raw in manifest.get("bursts") or []:
        # Read a short-lived/WIP manifest liberally so it can be repaired, but
        # never republish operational content-alignment coordinates.
        entry = {field: raw.get(field) for field in _PUBLIC_BURST_FIELDS if field in raw}
        try:
            n = int(entry.get("samples") or 0)
        except (TypeError, ValueError) as exc:
            raise SemanticBurstIdentityError(
                f"archive burst has invalid sample count: {entry!r}"
            ) from exc
        if n <= 0:
            raise SemanticBurstIdentityError(
                f"archive burst has invalid sample count: {entry!r}"
            )
        segment_pcm = pcm[off:off + n]
        off += n
        if len(segment_pcm) != n:
            raise SemanticBurstIdentityError(
                f"archive is shorter than its manifest burst: {entry!r}"
            )
        out.append(_Segment(
            entry=entry,
            pcm=segment_pcm,
            sample_rate=sample_rate,
            # These appeared briefly in a WIP writer. Keep them only inside this
            # merge operation and strip them at the canonical boundary.
            epoch_start_sample=raw.get("epoch_start_sample"),
            timebase_hz=raw.get("timebase_hz"),
        ))
    if off != len(pcm):
        raise SemanticBurstIdentityError(
            f"archive PCM length {len(pcm)} does not match manifest total {off}"
        )
    return out


def manifest_includes(committed: dict, incoming: dict) -> bool:
    """Conservative schema-v2 retry check.

    Canonical manifests intentionally contain no content identity. Alignment and
    byte counts alone cannot prove that two intervals contain the same PCM, so
    this metadata-only fast path must decline and let ``merge_hourly`` decode and
    reconcile the audio. This may publish one redundant generation after a
    pending-commit recovery, but it cannot hide conflicting or duplicate audio.
    """
    del committed, incoming
    return False


def package(
    bucket: HourBucket,
    *,
    max_pcm_bytes: int = DEFAULT_MAX_ARCHIVE_PCM_BYTES,
) -> tuple[bytes, dict]:
    """Return (hourly_flac_bytes, manifest_dict). The caller serializes the
    manifest for the sibling JSON blob and feeds the same dict to the catalog."""
    # Decode before deduplication: canonical alignment plus actual PCM is the
    # durable overlap proof. Operational source/semantic identities are validated
    # by _entry_for_burst but never cross into the reader-facing manifest.
    if max_pcm_bytes <= 0:
        raise ValueError("max_pcm_bytes must be positive")
    encoded_bytes = sum(len(burst.flac) for burst in bucket.bursts)
    if encoded_bytes > max_pcm_bytes:
        raise DecodedPcmLimitExceeded(
            f"packaged input requires {encoded_bytes} encoded bytes; "
            f"limit is {max_pcm_bytes}"
        )
    segments: list[_Segment] = []
    decoded_bytes = 0
    for b in sorted(bucket.bursts, key=lambda item: (item.captured_ms, item.seq)):
        pcm = _decode(
            b.flac,
            b.codec,
            b.sample_rate,
            max_pcm_bytes=max_pcm_bytes - decoded_bytes,
        )
        decoded_bytes += int(pcm.nbytes)
        _check_pcm_budget(
            decoded_bytes, max_pcm_bytes, label="archive partition"
        )
        segments.append(_Segment(
            entry=_entry_for_burst(b, pcm),
            pcm=pcm,
            sample_rate=b.sample_rate,
            epoch_start_sample=b.epoch_start_sample,
            timebase_hz=b.timebase_hz,
        ))
    # Correct a KNOWN producer mis-stamp before overlap adjudication, so one
    # bad timestamp cannot cost the whole bucket its archive. Opt-in per device.
    shifted = absorb_producer_overlap(segments, bucket.device_id)
    if shifted:
        log.warning(
            "absorbed producer overlap for %s %s: %d burst(s) re-stamped to abut "
            "their predecessor (no audio discarded)",
            bucket.device_id, bucket.hour_key, shifted,
        )
    # Put a known-misbehaving producer onto its own stamp grid BEFORE overlap
    # adjudication, so one clock quirk cannot cost the whole bucket its archive.
    trimmed, dropped = trim_frames_to_grid(segments, bucket.device_id)
    if trimmed:
        log.warning(
            "trimmed %s %s to the stamp grid: %d frame(s), %d samples dropped; "
            "semantic identity recomputed over the retained audio",
            bucket.device_id, bucket.hour_key, trimmed, dropped,
        )
    ordered = sorted(_dedupe_segments(segments), key=_sort_key)
    pcm_parts = [segment.pcm for segment in ordered]
    entries = [segment.entry for segment in ordered]

    retained_bytes = sum(int(part.nbytes) for part in pcm_parts)
    _check_pcm_budget(
        retained_bytes, max_pcm_bytes, label="deduplicated archive partition"
    )
    pcm = np.concatenate(pcm_parts) if pcm_parts else np.zeros(0, dtype=np.int16)
    _check_pcm_budget(
        int(pcm.nbytes), max_pcm_bytes, label="concatenated archive partition"
    )
    buf = io.BytesIO()
    sf.write(buf, pcm, bucket.sample_rate or 16000, format="FLAC", subtype="PCM_16")
    flac_bytes = buf.getvalue()
    if len(flac_bytes) > max_pcm_bytes:
        raise DecodedPcmLimitExceeded(
            f"packaged FLAC requires {len(flac_bytes)} bytes; limit is "
            f"{max_pcm_bytes}"
        )

    manifest = {
        "device_id": bucket.device_id,
        "origin": bucket.origin,
        "hour": bucket.hour_key,
        "site": bucket.site,
        "sample_rate": bucket.sample_rate,
        "burst_count": len(ordered),
        "total_samples": int(len(pcm)),
        "duration_s": round(len(pcm) / (bucket.sample_rate or 16000), 2),
        "first_captured_ms": entries[0]["captured_ms"] if entries else None,
        "last_captured_ms": entries[-1]["captured_ms"] if entries else None,
        "hourly_flac_bytes": len(flac_bytes),
        "bursts": entries,
    }
    return flac_bytes, manifest


def merge_hourly(
    existing_flac: bytes, existing_manifest: dict,
    new_flac: bytes, new_manifest: dict, sample_rate: int,
    *, max_pcm_bytes: int = DEFAULT_MAX_ARCHIVE_PCM_BYTES,
) -> tuple[bytes, dict]:
    """MERGE-and-DEDUP a re-flush into an existing hour instead of overwriting it.

    The same (device, hour) is flushed more than once when late bursts arrive after
    the bucket's window closed — stragglers, a device backfilling, a restart that
    reopens the hour, or the same audio re-ingested. The old code wrote with
    `overwrite=True`, CLOBBERING the hour (data-loss bug); the fix before this one
    concatenated everything (dup bug). Existing and incoming segments now reconcile
    by decoded interval alignment and PCM, independent of operational provenance
    that is intentionally absent from the canonical manifest. Aligned/different PCM
    and unsafe overlaps fail explicitly. New and existing segments are rebuilt in
    capture order, so a late earlier burst is not physically appended to the end.
    Idempotent re-flushes return the existing FLAC byte-for-byte."""
    if max_pcm_bytes <= 0:
        raise ValueError("max_pcm_bytes must be positive")

    def _required_rate(manifest: dict, label: str) -> int:
        try:
            rate = int(manifest.get("sample_rate") or 0)
        except (TypeError, ValueError) as exc:
            raise SemanticBurstIdentityError(
                f"{label} archive has invalid sample_rate"
            ) from exc
        if rate <= 0:
            raise SemanticBurstIdentityError(
                f"{label} archive has invalid sample_rate"
            )
        return rate

    def _declared_pcm_bytes(manifest: dict, label: str) -> int:
        raw_samples = manifest.get("total_samples")
        if isinstance(raw_samples, bool):
            raise SemanticBurstIdentityError(
                f"{label} archive has invalid total_samples"
            )
        try:
            samples = int(raw_samples)
        except (TypeError, ValueError) as exc:
            raise SemanticBurstIdentityError(
                f"{label} archive has invalid total_samples"
            ) from exc
        if samples < 0:
            raise SemanticBurstIdentityError(
                f"{label} archive has invalid total_samples"
            )
        pcm_bytes = samples * np.dtype(np.int16).itemsize
        _check_pcm_budget(
            pcm_bytes, max_pcm_bytes, label=f"{label} archive"
        )
        return pcm_bytes

    for label, encoded in (
        ("existing", existing_flac), ("incoming", new_flac)
    ):
        if len(encoded) > max_pcm_bytes:
            raise DecodedPcmLimitExceeded(
                f"{label} FLAC requires {len(encoded)} bytes; limit is "
                f"{max_pcm_bytes}"
            )

    existing_declared_bytes = _declared_pcm_bytes(
        existing_manifest, "existing"
    )
    incoming_declared_bytes = _declared_pcm_bytes(new_manifest, "incoming")
    existing_rate = _required_rate(existing_manifest, "existing")
    incoming_rate = _required_rate(new_manifest, "incoming")
    try:
        requested_rate = int(sample_rate or incoming_rate)
    except (TypeError, ValueError) as exc:
        raise SemanticBurstIdentityError(
            "incoming bucket has invalid sample_rate"
        ) from exc
    if requested_rate <= 0:
        raise SemanticBurstIdentityError(
            "incoming bucket has invalid sample_rate"
        )
    if existing_rate != incoming_rate or incoming_rate != requested_rate:
        raise SemanticBurstIdentityError(
            "archive sample-rate conflict: "
            f"existing={existing_rate}, incoming={incoming_rate}, "
            f"bucket={requested_rate}"
        )

    sr = incoming_rate
    raw_existing = _segments_from_archive(
        existing_flac,
        existing_manifest,
        sr,
        max_pcm_bytes=max_pcm_bytes,
    )
    actual_existing_bytes = sum(
        int(segment.pcm.nbytes) for segment in raw_existing
    )
    if actual_existing_bytes != existing_declared_bytes:
        raise SemanticBurstIdentityError(
            "existing decoded PCM does not match manifest total_samples"
        )
    existing = _dedupe_segments(raw_existing)
    incoming = _segments_from_archive(
        new_flac,
        new_manifest,
        sr,
        max_pcm_bytes=max_pcm_bytes,
    )
    actual_incoming_bytes = sum(
        int(segment.pcm.nbytes) for segment in incoming
    )
    if actual_incoming_bytes != incoming_declared_bytes:
        raise SemanticBurstIdentityError(
            "incoming decoded PCM does not match manifest total_samples"
        )
    combined = _dedupe_segments([*existing, *incoming])
    ordered = sorted(combined, key=_sort_key)
    merged_pcm_bytes = sum(int(segment.pcm.nbytes) for segment in ordered)
    _check_pcm_budget(
        merged_pcm_bytes, max_pcm_bytes, label="merged archive partition"
    )

    # Any changed PCM sequence is rebuilt in capture order, including cleanup of
    # a mixed-rollout archive that already contained a duplicate segment.
    existing_signature = [
        (len(segment.pcm), _actual_hash(segment)) for segment in raw_existing
    ]
    merged_signature = [
        (len(segment.pcm), _actual_hash(segment)) for segment in ordered
    ]
    if merged_signature == existing_signature:
        flac_bytes = existing_flac
        total_samples = sum(len(segment.pcm) for segment in ordered)
    else:
        merged = (
            np.concatenate([segment.pcm for segment in ordered])
            if ordered else np.zeros(0, dtype=np.int16)
        )
        _check_pcm_budget(
            int(merged.nbytes), max_pcm_bytes,
            label="concatenated merged archive partition",
        )
        total_samples = int(len(merged))
        buf = io.BytesIO()
        sf.write(buf, merged, sr, format="FLAC", subtype="PCM_16")
        flac_bytes = buf.getvalue()
        if len(flac_bytes) > max_pcm_bytes:
            raise DecodedPcmLimitExceeded(
                f"merged FLAC requires {len(flac_bytes)} bytes; limit is "
                f"{max_pcm_bytes}"
            )

    def _cap(vals, fn):
        vals = [v for v in vals if isinstance(v, (int, float))]
        return fn(vals) if vals else None

    bursts = [segment.entry for segment in ordered]
    caps = [b.get("captured_ms") for b in bursts]
    # Strip provenance emitted by any pre-cutover/WIP writer. Preserve every
    # established top-level reader field, including enrichment and commit data.
    public_existing = {
        key: value for key, value in existing_manifest.items()
        if key not in _OPERATIONAL_PROVENANCE_FIELDS
    }
    manifest = {
        **public_existing,
        "burst_count": len(bursts),
        "total_samples": total_samples,
        "duration_s": round(total_samples / sr, 2),
        "first_captured_ms": _cap(caps, min),
        "last_captured_ms": _cap(caps, max),
        "hourly_flac_bytes": len(flac_bytes),
        "bursts": bursts,
        "merged": True,
        "flush_count": int(existing_manifest.get("flush_count", 1)) + 1,
    }
    return flac_bytes, manifest
