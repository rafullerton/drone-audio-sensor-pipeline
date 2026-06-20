"""Signed data plane: sign each burst (Barrel Proof) and POST to `ingest`.

A drop-in for :class:`RedisDataPlane` (same ``connect``/``publish_burst``/``close``)
that makes the simulated fleet behave like real phones — sign the burst manifest
with the device's P-256 key, attach it as ``X-Device-JWS``, and POST to the ingest
HTTPS endpoint. Selected by ``SIM_SIGNED=1``; otherwise the simulator XADDs to
Redis directly.
"""

from __future__ import annotations

import json
import logging
import time
import uuid

import aiohttp

from .signing import burst_jws, kid_for, load_private_key, sha256_b64url

log = logging.getLogger("dronesim.ingest")


class IngestDataPlane:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.ingest
        self._session: aiohttp.ClientSession | None = None
        # One boot_id for this sim process (like a phone's boot); device_id keeps
        # each device's replay/sequence space distinct.
        self._boot_id = str(uuid.uuid4())
        # device_id -> (private_key, kid)
        self._keys: dict[str, tuple] = {}
        if self._cfg.signing_keys:
            try:
                for dev, pem in json.loads(self._cfg.signing_keys).items():
                    pk = load_private_key(pem)
                    self._keys[dev] = (pk, kid_for(pk))
            except (ValueError, TypeError) as e:
                log.error("SIM_SIGNING_KEYS is not a valid {device_id: pem} map: %s", e)

    async def connect(self) -> None:
        if not self._cfg.url:
            raise RuntimeError("SIM_SIGNED is on but SIM_INGEST_URL is empty")
        self._session = aiohttp.ClientSession()
        log.info("signed data plane -> %s (%d device keys loaded)",
                 self._cfg.url, len(self._keys))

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
        assert self._session is not None, "connect() first"
        keypair = self._keys.get(device_id)
        if keypair is None:
            raise RuntimeError(f"no signing key for {device_id}")
        private_key, kid = keypair

        jws = burst_jws(
            private_key, kid, device_id=device_id, message_id=str(uuid.uuid4()),
            boot_id=self._boot_id, sequence=seq, captured_ms=captured_ms,
            sample_rate=sample_rate, duration_ms=duration_ms, codec="flac",
            latitude=latitude, longitude=longitude, altitude=altitude,
            audio_sha256=sha256_b64url(flac),
        )
        headers = {
            "Content-Type": "application/octet-stream",
            "X-Device-JWS": jws,
            "x-device-id": device_id,
            "x-seq": str(seq),
            "x-captured-ms": str(captured_ms),
            "x-sample-rate": str(sample_rate),
            "x-duration-ms": str(duration_ms),
            "x-codec": "flac",
            # Server stamps site/origin for mapped devices; sent as a fallback for
            # the unsigned path (so a not-yet-verified sim burst still tags sim).
            "x-origin": origin or "sim",
            "x-site": site_label,
            "x-lat": repr(latitude),
            "x-lon": repr(longitude),
            "x-session-id": session_id,
        }
        if self._cfg.token:
            headers["Authorization"] = f"Bearer {self._cfg.token}"

        async with self._session.post(self._cfg.url, data=flac, headers=headers) as resp:
            if resp.status not in (200, 202):
                text = (await resp.text())[:200]
                raise RuntimeError(f"ingest {resp.status}: {text}")
            return str(captured_ms).encode()  # opaque id; the sim doesn't use it

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
