"""Redis Streams sink.

Writes a burst to the ``audio_bursts`` stream using the SAME field schema the
simulator's data plane produces, so every downstream consumer (resampler,
archiver, detector) works identically whether the burst came from a real phone
(via this service) or the simulator (direct XADD).

Two write paths:
  * ``publish_burst`` — the legacy/unsigned path (plain XADD), used until a burst
    carries a verified signature. Stamps ``signature_verified=0``.
  * ``publish_burst_verified`` — the signed path. Runs an **atomic Lua script**
    (§6) that, in one round-trip, rejects a revoked kid, rejects a replayed
    ``message_id``, enforces a per-``(device, boot_id)`` sequence sliding window,
    and only then XADDs. A pipeline can't do this — XADD must be *conditional* on
    dedup, which only a script (or MULTI/WATCH) guarantees, and it is
    multi-replica safe.
"""

from __future__ import annotations

import json
import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("ingest.redis")

# KEYS: 1=stream  2=msgid-dedup  3=seq-zset(device:boot)  4=revoked set
#       5=seq high-water (device:boot)
# ARGV: 1=maxlen 2=msgid_ttl_ms 3=kid 4=sequence 5=window 6=seq_ttl_ms
#       7.. = flattened field/value pairs for XADD
# Returns {'OK', id} on success, else {'REVOKED'|'DUP'|'DUP_SEQ'|'STALE'}.
# The high-water mark is kept in its own string key (KEYS[5]) rather than read
# back via ZRANGE WITHSCORES — the flat-vs-nested WITHSCORES return differs
# across Lua runtimes, and a plain GET/SET is unambiguous and cheaper.
REPLAY_SCRIPT = """
local unpack = unpack or table.unpack
if redis.call('SISMEMBER', KEYS[4], ARGV[3]) == 1 then return {'REVOKED'} end
if redis.call('EXISTS', KEYS[2]) == 1 then return {'DUP'} end
local seq = tonumber(ARGV[4])
local window = tonumber(ARGV[5])
local hi = seq
local stored = redis.call('GET', KEYS[5])
if stored then
  local prev = tonumber(stored)
  if seq <= (prev - window) then
    -- A large backward jump. The phone's Gen 3.46 recorder-recycle restarts the
    -- burst sequence at 0 WITHOUT rotating boot_id, so an in-boot reset presents
    -- a near-zero seq against a high water-mark. Treat that as a NEW sequence
    -- epoch (clear this device:boot seq state) instead of STALE — otherwise every
    -- post-recycle burst is rejected and audio delivery silently stops while SoH
    -- keeps flowing. A genuine replay re-presents a HIGH prior seq (>= window),
    -- which still returns STALE. (Gen 3.47 keeps seq monotonic across recycles,
    -- making this branch unnecessary for updated phones.)
    -- Trigger only for a near-zero restart (a recycle begins at 0; 64 tolerates a
    -- few lost initial bursts) AGAINST a substantial high-water (prev >= 256, i.e.
    -- real accumulated traffic) — the signature of an hourly recorder-recycle, not
    -- a small out-of-order/stale seq. Replay surface this opens is just seq 0..63.
    if seq < 64 and prev >= 256 then
      redis.call('DEL', KEYS[3])
      prev = seq
    else
      return {'STALE'}
    end
  end
  if prev > hi then hi = prev end
end
if redis.call('ZSCORE', KEYS[3], ARGV[4]) then return {'DUP_SEQ'} end
redis.call('ZADD', KEYS[3], seq, ARGV[4])
redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', hi - window)
redis.call('PEXPIRE', KEYS[3], tonumber(ARGV[6]))
redis.call('SET', KEYS[5], hi, 'PX', tonumber(ARGV[6]))
redis.call('SET', KEYS[2], '1', 'PX', tonumber(ARGV[2]))
local fields = {}
for i = 7, #ARGV do fields[#fields + 1] = ARGV[i] end
local id = redis.call('XADD', KEYS[1], 'MAXLEN', '~', ARGV[1], '*', unpack(fields))
return {'OK', id}
"""


class ReplayRejected(Exception):
    """The atomic script rejected the burst (revoked / duplicate / stale seq)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class RedisSink:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.redis_url, decode_responses=False)
        await self._client.ping()
        log.info("redis sink connected: stream=%s", self._cfg.stream_key)

    async def ping(self) -> bool:
        if self._client is None:
            return False
        try:
            return bool(await self._client.ping())
        except Exception:
            return False

    def _fields(
        self,
        *,
        device_id: str,
        session_id: str,
        seq: int,
        sample_rate: int,
        codec: str,
        duration_ms: int,
        captured_ms: int,
        latitude: float | None,
        longitude: float | None,
        altitude: float | None,
        site_label: str,
        origin: str,
        audio: bytes,
        message_id: str,
        boot_id: str,
        kid: str,
        signature_verified: bool,
        transport: str,
    ) -> dict[bytes, bytes]:
        return {
            b"device_id": device_id.encode(),
            b"session_id": session_id.encode(),
            b"seq": str(seq).encode(),
            b"sample_rate": str(sample_rate).encode(),
            b"codec": (codec or "flac").encode(),
            b"duration_ms": str(duration_ms).encode(),
            b"captured_ms": str(captured_ms).encode(),
            # Cloud-receipt timestamp (server clock) — the start of "data-detect"
            # latency. captured_ms is the DEVICE clock; received_ms is ours, so
            # received_ms -> confirmed_ms is skew-free in-cloud processing time.
            b"received_ms": str(int(time.time() * 1000)).encode(),
            b"lat": (repr(latitude) if latitude is not None else "").encode(),
            b"lon": (repr(longitude) if longitude is not None else "").encode(),
            b"alt": (repr(altitude) if altitude is not None else "").encode(),
            b"site": site_label.encode(),
            b"origin": (origin or "device").encode(),
            # Signing provenance (§6). signature_verified is authoritative
            # downstream — absent/0 is treated as unverified, never assumed true.
            b"message_id": message_id.encode(),
            b"boot_id": boot_id.encode(),
            b"kid": kid.encode(),
            b"signature_verified": (b"1" if signature_verified else b"0"),
            b"transport": (transport or "direct").encode(),
            b"audio": audio,
        }

    async def publish_burst(
        self,
        *,
        device_id: str,
        session_id: str,
        seq: int,
        sample_rate: int,
        codec: str,
        duration_ms: int,
        captured_ms: int,
        latitude: float | None,
        longitude: float | None,
        site_label: str,
        origin: str,
        audio: bytes,
        altitude: float | None = None,
        transport: str = "direct",
        message_id: str = "",
        boot_id: str = "",
        kid: str = "",
        signature_verified: bool = False,
        stream_key: str | None = None,
    ) -> bytes:
        """Plain XADD (no replay check). Used for unsigned bursts and for SHADOW
        mode (verified-but-not-enforced): pass signature_verified + the signed
        fields for observability without dropping anything. ``stream_key``
        overrides the destination ring (OWA site → audio_bursts_owa)."""
        assert self._client is not None, "connect() first"
        fields = self._fields(
            device_id=device_id, session_id=session_id, seq=seq,
            sample_rate=sample_rate, codec=codec, duration_ms=duration_ms,
            captured_ms=captured_ms, latitude=latitude, longitude=longitude,
            altitude=altitude, site_label=site_label, origin=origin, audio=audio,
            message_id=message_id, boot_id=boot_id, kid=kid,
            signature_verified=signature_verified, transport=transport,
        )
        await self._record_latency(device_id, captured_ms)
        return await self._client.xadd(
            stream_key or self._cfg.stream_key, fields,
            maxlen=self._cfg.maxlen, approximate=True,
        )

    async def publish_burst_verified(
        self,
        *,
        device_id: str,
        session_id: str,
        seq: int,
        sample_rate: int,
        codec: str,
        duration_ms: int,
        captured_ms: int,
        latitude: float | None,
        longitude: float | None,
        altitude: float | None,
        site_label: str,
        origin: str,
        audio: bytes,
        message_id: str,
        boot_id: str,
        kid: str,
        transport: str = "direct",
        stream_key: str | None = None,
    ) -> bytes:
        """Signed path: atomic revoked/replay/sequence check + XADD. Raises
        [ReplayRejected] if duplicate, stale, or from a revoked kid.
        ``stream_key`` overrides the destination ring (OWA site →
        audio_bursts_owa); dedup/seq/revocation keys are ring-independent."""
        assert self._client is not None, "connect() first"
        fields = self._fields(
            device_id=device_id, session_id=session_id, seq=seq,
            sample_rate=sample_rate, codec=codec, duration_ms=duration_ms,
            captured_ms=captured_ms, latitude=latitude, longitude=longitude,
            altitude=altitude, site_label=site_label, origin=origin, audio=audio,
            message_id=message_id, boot_id=boot_id, kid=kid,
            signature_verified=True, transport=transport,
        )
        flat: list = []
        for k, v in fields.items():
            flat.append(k)
            flat.append(v)

        seq_base = f"{self._cfg.seq_prefix}{device_id}:{boot_id}"
        keys = [
            (stream_key or self._cfg.stream_key).encode(),
            f"{self._cfg.dedup_prefix}{message_id}".encode(),
            seq_base.encode(),
            self._cfg.revoked_set.encode(),
            f"{seq_base}:hi".encode(),
        ]
        args = [
            str(self._cfg.maxlen).encode(),
            str(self._cfg.msgid_ttl_ms).encode(),
            kid.encode(),
            str(seq).encode(),
            str(self._cfg.replay_window).encode(),
            str(self._cfg.seq_ttl_ms).encode(),
            *flat,
        ]
        # EVAL (script re-sent each call; it is tiny) rather than register_script —
        # avoids EVALSHA cache-miss handling differences and is multi-replica safe.
        result = await self._client.eval(REPLAY_SCRIPT, len(keys), *keys, *args)
        status = result[0].decode() if isinstance(result[0], bytes) else result[0]
        if status == "OK":
            await self._record_latency(device_id, captured_ms)
            return result[1]
        raise ReplayRejected(status)

    async def publish_segment(
        self,
        *,
        device_id: str,
        session_id: str,
        seq: int,
        sample_rate: int,
        codec: str,
        duration_ms: int,
        captured_ms: int,
        latitude: float | None,
        longitude: float | None,
        altitude: float | None,
        site_label: str,
        origin: str,
        audio: bytes,
        message_id: str = "",
        boot_id: str = "",
        kid: str = "",
        signature_verified: bool = False,
        transport: str = "direct",
    ) -> bytes:
        """Pre-vetted audio segment → the `audio_segments` ring (archiver-only, no
        cascade). Same field schema as a burst PLUS `bypass_voice=1` so the
        archiver never voice-strips it (it is already-detected drone audio, not a
        candidate). Plain XADD — segments carry no replay window."""
        assert self._client is not None, "connect() first"
        fields = self._fields(
            device_id=device_id, session_id=session_id, seq=seq,
            sample_rate=sample_rate, codec=codec, duration_ms=duration_ms,
            captured_ms=captured_ms, latitude=latitude, longitude=longitude,
            altitude=altitude, site_label=site_label, origin=origin, audio=audio,
            message_id=message_id, boot_id=boot_id, kid=kid,
            signature_verified=signature_verified, transport=transport,
        )
        fields[b"bypass_voice"] = b"1"
        return await self._client.xadd(
            self._cfg.segments_stream_key, fields,
            maxlen=self._cfg.segments_maxlen, approximate=True,
        )

    async def publish_mag(
        self,
        *,
        device_id: str,
        seq: int,
        sample_rate: int,
        codec: str,
        duration_ms: int,
        captured_ms: int,
        latitude: float | None,
        longitude: float | None,
        altitude: float | None,
        site_label: str,
        origin: str,
        body: bytes,
        samples: int = 0,
        observed_hz: float = 0.0,
        dropped_samples: int = 0,
        message_id: str = "",
        boot_id: str = "",
        kid: str = "",
        signature_verified: bool = False,
        transport: str = "direct",
    ) -> bytes:
        """Magnetometer frame → the `mag_frames` ring.

        Reuses the burst field schema (so anything already able to read a burst
        envelope can read this) but lands on a SEPARATE stream: a mag frame is
        gzipped int16, not FLAC, and handing it to an audio consumer would be a
        decode error at best. The extra `samples`/`observed_hz`/`dropped_samples`
        fields let a consumer judge capture quality without decompressing the body.
        """
        assert self._client is not None, "connect() first"
        fields = self._fields(
            device_id=device_id, session_id="mag", seq=seq,
            sample_rate=sample_rate, codec=codec, duration_ms=duration_ms,
            captured_ms=captured_ms, latitude=latitude, longitude=longitude,
            altitude=altitude, site_label=site_label, origin=origin, audio=body,
            message_id=message_id, boot_id=boot_id, kid=kid,
            signature_verified=signature_verified, transport=transport,
        )
        fields[b"samples"] = str(samples).encode()
        fields[b"observed_hz"] = str(observed_hz).encode()
        fields[b"dropped_samples"] = str(dropped_samples).encode()
        return await self._client.xadd(
            self._cfg.mag_stream_key, fields,
            maxlen=self._cfg.mag_maxlen, approximate=True,
        )

    async def publish_detection(self, fields: dict[bytes, bytes]) -> bytes:
        """XADD an edge detection to the `detections` stream (→ tak_publisher).
        Fields are the detections-stream schema built by [DetectionWriter]."""
        assert self._client is not None, "connect() first"
        return await self._client.xadd(
            self._cfg.detections_stream, fields,
            maxlen=self._cfg.detections_maxlen, approximate=True,
        )

    async def set_key_state(
        self, device_id: str, state: str,
        expires_at: float | None = None, enrolled_at: float | None = None,
    ) -> None:
        """Stamp the device's Barrel Proof state for the admin Sensors stoplight:
        'verified' (green) / 'failed' (red) / 'unsigned' (yellow), plus the key's
        expiry + last-register (enrolled) times. Stored as compact JSON. Best-effort
        — a telemetry write must never break ingestion."""
        if self._client is None or not device_id:
            return
        rec = {"state": state, "at": int(time.time())}
        if expires_at is not None:
            rec["expires_at"] = int(expires_at)
        if enrolled_at is not None:
            rec["enrolled_at"] = int(enrolled_at)
        try:
            await self._client.hset(self._cfg.keystate_hash, device_id,
                                    json.dumps(rec, separators=(",", ":")))
        except Exception as exc:  # noqa: BLE001
            log.debug("key-state write failed: %s", exc)

    async def set_soh(self, device_id: str, soh: dict) -> None:
        """Store a device's verified SoH (battery/temp/charging/RSSI/loc) for the
        admin — the transport-neutral replacement for IoT-Hub twin SoH. Best-effort."""
        if self._client is None or not device_id:
            return
        rec = {**soh, "at": int(time.time())}
        # Normalize a bare latitude/longitude SoH into a structured location object
        # {ts,accM,lat,lon}. The admin fix-time indicator keys off location.ts, so a
        # device that reports scalar coords with no location object (Gaugers, gov
        # feeds — the shape only Bonded phones DON'T use) otherwise reads "no GPS
        # fix" despite real coordinates. Never clobber an existing location object
        # (Bonded already send one); 0/0 (Null Island) is not a real fix. Applies to
        # ALL device types, so the fix time is correct everywhere (Map/Tracking too),
        # not just the SoH view.
        _lat, _lon = rec.get("latitude"), rec.get("longitude")
        if (not isinstance(rec.get("location"), dict)
                and isinstance(_lat, (int, float)) and isinstance(_lon, (int, float))
                and not (_lat == 0 and _lon == 0)):
            rec["location"] = {
                "ts": rec.get("captured_ms") or rec.get("capturedMs") or rec.get("sohReportedAtMs"),
                "accM": rec.get("gpsAccuracyM"),
                "lat": _lat, "lon": _lon,
            }
        try:
            await self._client.hset(self._cfg.soh_hash, device_id,
                                    json.dumps(rec, separators=(",", ":")))
        except Exception as exc:  # noqa: BLE001
            log.debug("soh write failed: %s", exc)

    async def _record_latency(self, device_id: str, captured_ms: int) -> None:
        """Per-device delivery latency = received_ms(now, server clock) -
        captured_ms(device clock), for the admin. Makes "odd latency" visible; a
        NEGATIVE value flags a device whose clock runs AHEAD (TimeSync not holding).
        One HSET per burst; a smoothed EWMA rides alongside the last sample.
        Best-effort — a metric write must never break ingestion."""
        if self._client is None or not device_id or not captured_ms:
            return
        now = int(time.time() * 1000)
        lat = now - int(captured_ms)
        try:
            prev = await self._client.hget(self._cfg.latency_hash, device_id)
            ewma = lat
            if prev:
                try:
                    ewma = round(0.8 * json.loads(prev).get("ewma_ms", lat) + 0.2 * lat)
                except Exception:  # noqa: BLE001
                    pass
            await self._client.hset(self._cfg.latency_hash, device_id, json.dumps(
                {"last_ms": lat, "ewma_ms": ewma, "at": now}, separators=(",", ":")))
        except Exception as exc:  # noqa: BLE001
            log.debug("latency write failed: %s", exc)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
