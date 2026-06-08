"""Redis stream consumer — reads bursts off the source stream (16k preferred,
8k fallback) and decodes the FLAC to int16 PCM for scoring."""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass

import numpy as np
import redis.asyncio as aioredis
import soundfile as sf

log = logging.getLogger("detector.consumer")

# Raw-PCM codecs the phone falls back to when its MediaCodec FLAC encoder is
# unavailable (it sends int16 little-endian mono with codec="" -> "pcm16").
_RAW_PCM_CODECS = {"", "pcm16", "pcm", "raw", "s16le"}


def _encode_flac(pcm16: np.ndarray, sample_rate: int) -> bytes:
    """Normalize decoded audio back to FLAC so candidates forwarded to the
    validator are always a valid container, regardless of the source codec."""
    buf = io.BytesIO()
    sf.write(buf, pcm16, sample_rate, format="FLAC", subtype="PCM_16")
    return buf.getvalue()


def _decode_flac(blob: bytes) -> tuple[np.ndarray, int]:
    """Decode a FLAC blob to int16 mono PCM.

    Fast path: libsndfile (soundfile), reading frames in blocks so we don't
    trust the STREAMINFO total-samples count. That's enough for the simulator's
    clean FLAC, but the Android MediaCodec FLAC encoder emits a container that
    libsndfile rejects ("array is too big" / "psf_fseek failed"). For anything
    libsndfile can't handle we fall back to ffmpeg (PyAV), which is far more
    tolerant of real-world encoder output."""
    try:
        with sf.SoundFile(io.BytesIO(blob)) as snd:
            sr = snd.samplerate
            blocks = []
            while True:
                block = snd.read(frames=65536, dtype="int16", always_2d=False)
                if len(block) == 0:
                    break
                blocks.append(block)
        pcm = np.concatenate(blocks) if blocks else np.zeros(0, dtype="int16")
        return pcm, sr
    except Exception as e:
        log.debug("soundfile decode failed (%s); falling back to ffmpeg", e)
        return _decode_with_ffmpeg(blob)


def _decode_with_ffmpeg(blob: bytes) -> tuple[np.ndarray, int]:
    """Tolerant decode via ffmpeg (PyAV). Downmixes to mono int16."""
    import av  # lazy: only phone-sourced FLAC needs this

    with av.open(io.BytesIO(blob)) as container:
        stream = container.streams.audio[0]
        sr = stream.codec_context.sample_rate
        resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=sr)
        chunks = []
        for frame in container.decode(stream):
            for rframe in resampler.resample(frame):
                chunks.append(rframe.to_ndarray().reshape(-1))
    pcm = np.concatenate(chunks).astype(np.int16) if chunks else np.zeros(0, dtype="int16")
    return pcm, sr


@dataclass
class Burst:
    msg_id: bytes
    device_id: str
    origin: str
    seq: int
    captured_ms: int
    received_ms: int
    sample_rate: int
    duration_ms: int
    site: str
    lat: str
    lon: str
    codec: str
    flac: bytes
    pcm16: np.ndarray


class StreamConsumer:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._client: aioredis.Redis | None = None
        self._stream: str = self._cfg.source_stream

    @property
    def stream(self) -> str:
        return self._stream

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.url, decode_responses=False)
        await self._client.ping()
        # AE prefers 16k: use source_stream if it exists, else the 8k fallback.
        if not await self._client.exists(self._cfg.source_stream) and await self._client.exists(
            self._cfg.fallback_stream
        ):
            self._stream = self._cfg.fallback_stream
            log.info("16k stream absent; consuming 8k fallback %s", self._stream)
        try:
            await self._client.xgroup_create(self._stream, self._cfg.group, id="0", mkstream=True)
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
        log.info("detector consuming %s (group=%s)", self._stream, self._cfg.group)

    async def read(self) -> list[Burst]:
        assert self._client is not None
        try:
            resp = await self._client.xreadgroup(
                self._cfg.group, self._cfg.consumer, {self._stream: ">"},
                count=self._cfg.batch_count, block=self._cfg.block_ms,
            )
        except aioredis.TimeoutError:
            return []
        out: list[Burst] = []
        for _stream, entries in resp or []:
            for msg_id, f in entries:
                try:
                    out.append(self._to_burst(msg_id, f))
                except Exception as e:  # malformed entry — ack-skip it
                    codec = f.get(b"codec", b"?").decode(errors="replace")
                    audio = f.get(b"audio", b"")
                    log.warning(
                        "bad burst %s: %s [codec=%s bytes=%d head=%s]",
                        msg_id, e, codec, len(audio), audio[:4].hex(),
                    )
                    await self.ack([msg_id])
        return out

    @staticmethod
    def _to_burst(msg_id: bytes, f: dict) -> Burst:
        audio = f[b"audio"]
        codec = f.get(b"codec", b"flac").decode().lower()
        sr_hint = int(f[b"sample_rate"]) if f.get(b"sample_rate") else None
        if codec in _RAW_PCM_CODECS:
            # Raw int16 LE mono PCM (phone FLAC-encoder fallback). soundfile
            # can't read it (no container) — interpret directly.
            pcm = np.frombuffer(audio, dtype="<i2")
            sr = sr_hint or 16000
        else:
            pcm, sr = _decode_flac(audio)
        # Always forward a freshly-encoded FLAC: the validator sf.read()s the
        # candidate audio, and the phone's MediaCodec FLAC carries a bogus
        # STREAMINFO frame count that breaks a naive read. Re-encoding from the
        # decoded PCM guarantees downstream gets a clean container.
        flac = _encode_flac(pcm, sr)
        return Burst(
            msg_id=msg_id,
            device_id=f[b"device_id"].decode(),
            origin=f.get(b"origin", b"device").decode(),
            seq=int(f[b"seq"]),
            captured_ms=int(f[b"captured_ms"]),
            received_ms=int(f.get(b"received_ms", b"0") or b"0"),
            sample_rate=sr_hint or sr,
            duration_ms=int(f.get(b"duration_ms", b"5000")),
            site=f.get(b"site", b"").decode(),
            lat=f.get(b"lat", b"").decode(),
            lon=f.get(b"lon", b"").decode(),
            codec=codec,
            flac=flac,
            pcm16=pcm,
        )

    async def ack(self, msg_ids: list[bytes]) -> None:
        if msg_ids and self._client is not None:
            await self._client.xack(self._stream, self._cfg.group, *msg_ids)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
