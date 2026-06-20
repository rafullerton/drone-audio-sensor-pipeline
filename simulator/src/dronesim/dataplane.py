"""Data plane — Redis Streams producer.

Each 5-second FLAC burst is one ``XADD`` to a single fleet-wide stream, capped
with an approximate ``MAXLEN`` so the data stays memory-bounded and ephemeral.
The detector pool reads this stream through a consumer group; this module only
produces.

Wire schema (one stream entry):

    device_id    str    originating station
    session_id   str    per-connection UUID
    seq          int    monotonic burst counter within the session
    sample_rate  int    16000
    codec        str    "flac"
    duration_ms  int    5000
    captured_ms  int    capture wall-clock (epoch ms)
    lat / lon    float  station location (str-encoded)
    site         str    site label
    audio        bytes  FLAC payload

All field values are stored as bytes (the client runs with
``decode_responses=False``) so the binary ``audio`` field rides alongside the
string metadata without base64 inflation.
"""

from __future__ import annotations

import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("dronesim.dataplane")


class RedisDataPlane:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(
            self._cfg.connection_url(),
            decode_responses=False,
        )
        await self._client.ping()
        log.info("data plane connected: stream=%s", self._cfg.stream_key)

    async def publish_burst(
        self,
        *,
        device_id: str,
        session_id: str,
        seq: int,
        sample_rate: int,
        duration_ms: int,
        captured_ms: int,
        latitude: float,
        longitude: float,
        site_label: str,
        flac: bytes,
        origin: str = "sim",
        altitude: float | None = None,
    ) -> bytes:
        assert self._client is not None, "connect() first"
        fields = {
            b"device_id": device_id.encode(),
            b"session_id": session_id.encode(),
            b"seq": str(seq).encode(),
            b"sample_rate": str(sample_rate).encode(),
            b"codec": b"flac",
            b"duration_ms": str(duration_ms).encode(),
            b"captured_ms": str(captured_ms).encode(),
            # Cloud-receipt stamp (server clock) for the data-detect latency —
            # the simulator XADDs directly, so it stamps its own emit time.
            b"received_ms": str(int(time.time() * 1000)).encode(),
            b"lat": repr(latitude).encode(),
            b"lon": repr(longitude).encode(),
            b"alt": (repr(altitude) if altitude is not None else "").encode(),
            b"site": site_label.encode(),
            b"origin": origin.encode(),
            b"audio": flac,
        }
        return await self._client.xadd(
            self._cfg.stream_key,
            fields,
            maxlen=self._cfg.maxlen,
            approximate=True,
        )

    async def send_soh(self, device_id: str, soh: dict) -> None:
        """Local-dev path writes SoH straight to Redis sensors:soh (the signed
        /v1/soh path is only meaningful through cloud ingest)."""
        if self._client is None or not device_id:
            return
        import json as _json
        import time as _time
        rec = {**soh, "captured_ms": int(_time.time() * 1000),
               "signature_verified": False, "at": int(_time.time())}
        try:
            await self._client.hset("sensors:soh", device_id,
                                    _json.dumps(rec, separators=(",", ":")))
        except Exception:  # noqa: BLE001
            pass

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
