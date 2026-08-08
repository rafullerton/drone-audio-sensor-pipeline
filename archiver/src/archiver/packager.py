"""Package a device's hour of bursts into a single FLAC blob + manifest.

Each stream entry is one 5-second FLAC burst. We decode them, concatenate the
PCM in capture order, and re-encode a single hourly FLAC. A sidecar JSON
manifest records exactly which bursts went in (seq, timestamp, samples) so the
hourly file is auditable and gaps are visible.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field

import numpy as np
import soundfile as sf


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
    bursts: list[Burst] = field(default_factory=list)
    msg_ids: list[bytes] = field(default_factory=list)  # stream ids to ack on flush
    # Outbox blob names for EVERY burst added (kept or later voice-stripped), so the
    # flush deletes them all once the hour is durably archived.
    outbox_names: list[str] = field(default_factory=list)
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
        if msg_id is not None:
            self.seen_ids.add(msg_id)
            self.msg_ids.append(msg_id)


# Raw-PCM codecs the phone falls back to when MediaCodec FLAC is unavailable.
_RAW_PCM_CODECS = {"", "pcm16", "pcm", "raw", "s16le"}


def _decode(audio: bytes, codec: str = "flac", sample_rate_hint: int | None = None) -> np.ndarray:
    """Decode a burst to int16 mono PCM, codec-aware and tolerant of the phones'
    FLAC. Mirrors the detector/AST decoder: raw PCM is read directly; FLAC is
    block-read (so we don't trust the MediaCodec STREAMINFO frame count, which
    breaks a naive sf.read -> "array is too big"), with an ffmpeg (PyAV)
    fallback for anything soundfile still can't read."""
    codec = (codec or "flac").lower()
    if codec in _RAW_PCM_CODECS:
        return np.frombuffer(audio, dtype="<i2")
    try:
        with sf.SoundFile(io.BytesIO(audio)) as snd:
            blocks = []
            while True:
                block = snd.read(frames=65536, dtype="int16", always_2d=False)
                if len(block) == 0:
                    break
                blocks.append(block)
        return np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.int16)
    except Exception:
        return _decode_with_ffmpeg(audio)


def _decode_with_ffmpeg(blob: bytes) -> np.ndarray:
    import av  # lazy: only phone-sourced FLAC needs this

    with av.open(io.BytesIO(blob)) as container:
        stream = container.streams.audio[0]
        sr = stream.codec_context.sample_rate or 16000
        resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=sr)
        chunks = []
        for frame in container.decode(stream):
            for rframe in resampler.resample(frame):
                chunks.append(rframe.to_ndarray().reshape(-1))
    return np.concatenate(chunks).astype(np.int16) if chunks else np.zeros(0, dtype=np.int16)


def package(bucket: HourBucket) -> tuple[bytes, dict]:
    """Return (hourly_flac_bytes, manifest_dict). The caller serializes the
    manifest for the sibling JSON blob and feeds the same dict to the catalog."""
    # Dedup by (captured_ms, seq) — the burst's true identity. The msg_id guard in
    # HourBucket.add only catches the SAME stream entry (reclaim re-delivery); this
    # also drops the SAME burst re-ingested under a NEW msg_id (a backfill/re-drop of
    # the same audio), so it is never counted or concatenated twice.
    ordered = sorted(bucket.bursts, key=lambda b: (b.captured_ms, b.seq))
    seen: set[tuple[int, int]] = set()
    unique = []
    for b in ordered:
        k = (b.captured_ms, b.seq)
        if k in seen:
            continue
        seen.add(k)
        unique.append(b)
    ordered = unique
    pcm_parts: list[np.ndarray] = []
    entries = []
    for b in ordered:
        pcm = _decode(b.flac, b.codec, b.sample_rate)
        pcm_parts.append(pcm)
        entries.append(
            {
                "seq": b.seq,
                "captured_ms": b.captured_ms,
                "samples": int(len(pcm)),
                "flac_bytes": len(b.flac),
            }
        )

    pcm = np.concatenate(pcm_parts) if pcm_parts else np.zeros(0, dtype=np.int16)
    buf = io.BytesIO()
    sf.write(buf, pcm, bucket.sample_rate or 16000, format="FLAC", subtype="PCM_16")
    flac_bytes = buf.getvalue()

    manifest = {
        "device_id": bucket.device_id,
        "origin": bucket.origin,
        "hour": bucket.hour_key,
        "site": bucket.site,
        "sample_rate": bucket.sample_rate,
        "burst_count": len(ordered),
        "total_samples": int(len(pcm)),
        "duration_s": round(len(pcm) / (bucket.sample_rate or 16000), 2),
        "first_captured_ms": ordered[0].captured_ms if ordered else None,
        "last_captured_ms": ordered[-1].captured_ms if ordered else None,
        "hourly_flac_bytes": len(flac_bytes),
        "bursts": entries,
    }
    return flac_bytes, manifest


def merge_hourly(
    existing_flac: bytes, existing_manifest: dict,
    new_flac: bytes, new_manifest: dict, sample_rate: int,
) -> tuple[bytes, dict]:
    """MERGE-and-DEDUP a re-flush into an existing hour instead of overwriting it.

    The same (device, hour) is flushed more than once when late bursts arrive after
    the bucket's window closed — stragglers, a device backfilling, a restart that
    reopens the hour, or the same audio re-ingested. The old code wrote with
    `overwrite=True`, CLOBBERING the hour (data-loss bug); the fix before this one
    concatenated everything (dup bug). Now we APPEND only the bursts not already in
    the existing hour, identified by (captured_ms, seq): slice the new FLAC's PCM by
    its manifest's per-burst `samples`, keep the slices whose key is new, and append
    those. Idempotent — re-flushing the identical hour changes nothing. Sequential
    per (device,hour) in the flush loop, so no race."""
    sr = sample_rate or existing_manifest.get("sample_rate") or 16000
    have = {(b.get("captured_ms"), b.get("seq")) for b in (existing_manifest.get("bursts") or [])}

    new_meta = new_manifest.get("bursts") or []
    pcm_b = _decode(new_flac, "flac", sr)
    kept_pcm: list[np.ndarray] = []
    kept_meta: list[dict] = []
    off = 0
    for e in new_meta:
        n = int(e.get("samples") or 0)
        seg = pcm_b[off:off + n]
        off += n
        k = (e.get("captured_ms"), e.get("seq"))
        if k in have:
            continue  # already archived this burst — skip (no duplicate)
        have.add(k)    # also guards dups WITHIN the new set
        kept_pcm.append(seg)
        kept_meta.append(e)

    if not kept_meta:
        # Nothing new — return the existing hour unchanged (idempotent), only
        # bumping flush_count so the re-flush is auditable.
        return existing_flac, {
            **existing_manifest,
            "merged": True,
            "flush_count": int(existing_manifest.get("flush_count", 1)) + 1,
        }

    pcm_a = _decode(existing_flac, "flac", sr)
    merged = np.concatenate([pcm_a, *kept_pcm]) if (len(pcm_a) or kept_pcm) else np.zeros(0, dtype=np.int16)
    buf = io.BytesIO()
    sf.write(buf, merged, sr, format="FLAC", subtype="PCM_16")
    flac_bytes = buf.getvalue()

    def _cap(vals, fn):
        vals = [v for v in vals if isinstance(v, (int, float))]
        return fn(vals) if vals else None

    bursts = (existing_manifest.get("bursts") or []) + kept_meta
    caps = [b.get("captured_ms") for b in bursts]
    manifest = {
        **existing_manifest,
        "burst_count": len(bursts),
        "total_samples": int(len(merged)),
        "duration_s": round(len(merged) / sr, 2),
        "first_captured_ms": _cap(caps, min),
        "last_captured_ms": _cap(caps, max),
        "hourly_flac_bytes": len(flac_bytes),
        "bursts": bursts,
        "merged": True,
        "flush_count": int(existing_manifest.get("flush_count", 1)) + 1,
    }
    return flac_bytes, manifest
