"""Signed data plane: sign each burst (Barrel Proof) and POST to `ingest`.

A drop-in for :class:`RedisDataPlane` (same ``connect``/``publish_burst``/``close``)
that makes the simulated fleet behave like real phones — sign the burst manifest
with the device's P-256 key, attach it as ``X-Device-JWS``, and POST to ingest.

Key rotation (test): each device starts on its bootstrap key (the `sim-signing-keys`
secret). On its first burst it **re-registers** (rotates) to a fresh in-process
key with a server-set expiry, learning ``key_expires_at`` from the signed ACK.
Thereafter, when within ``ROTATE_LEAD_S`` of expiry, it rolls again: generate a new
keypair, send the new public key **signed by the current private key**, wait for the
server ACK, and only then sign with the new key — exactly the handshake the real
Bonded phone will use.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass

import aiohttp

from .signing import (
    burst_jws,
    kid_for,
    load_private_key,
    new_keypair,
    public_key_to_jwk,
    sha256_b64url,
    sign_compact,
)

log = logging.getLogger("dronesim.ingest")


@dataclass
class _KeyState:
    private_key: object
    kid: str
    expires_at: float | None  # None until the first (re-register) rotation


def _b64url_decode(text: str) -> bytes:
    import base64
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class IngestDataPlane:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.ingest
        self._session: aiohttp.ClientSession | None = None
        self._boot_id = str(uuid.uuid4())
        self._keys: dict[str, _KeyState] = {}
        # Per-device rotation lock: _ensure_key is called from BOTH the burst path
        # (5 s) and the SoH path (60 s). Without this, two concurrent rotations fire
        # for one device — one revokes the key the other (and in-memory state) keeps
        # using -> "revoked kid" verify failures. Serialize per device.
        self._rotate_locks: dict[str, asyncio.Lock] = {}
        if self._cfg.signing_keys:
            try:
                for dev, pem in json.loads(self._cfg.signing_keys).items():
                    pk = load_private_key(pem)
                    self._keys[dev] = _KeyState(pk, kid_for(pk), None)
            except (ValueError, TypeError) as e:
                log.error("SIM_SIGNING_KEYS is not a valid {device_id: pem} map: %s", e)

    async def connect(self) -> None:
        if not self._cfg.url:
            raise RuntimeError("SIM_SIGNED is on but SIM_INGEST_URL is empty")
        self._session = aiohttp.ClientSession()
        log.info("signed data plane -> %s (%d device keys; rotate ttl=%ss lead=%ss)",
                 self._cfg.url, len(self._keys), self._cfg.rotate_ttl_s, self._cfg.rotate_lead_s)

    @property
    def _rotate_url(self) -> str:
        return self._cfg.rotate_url or self._cfg.url.replace("/v1/bursts", "/v1/enrollment/rotate")

    @property
    def _status_url(self) -> str:
        return self._cfg.url.replace("/v1/bursts", "/v1/enrollment/status")

    async def _learn_expiry(self, device_id: str, st: _KeyState) -> float | None:
        """Learn the key's server-authoritative expiry via /v1/enrollment/status,
        instead of force-rotating a fresh (expires_at=None) key on boot. The old
        force-rotate revoked the bootstrap on every restart -> 'revoked kid' verify
        failures (the restart dance). Returns key_expires_at, or None if the key
        isn't active server-side."""
        try:
            payload = {"device_id": device_id,
                       "public_key_jwk": public_key_to_jwk(st.private_key),
                       "challenge": str(uuid.uuid4())}
            header = {"alg": "ES256", "typ": "status", "kid": st.kid}
            req = sign_compact(st.private_key, header,
                               json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
            assert self._session is not None
            async with self._session.post(self._status_url, data=req.encode("ascii"),
                                          headers={"Content-Type": "application/jose"}) as resp:
                if resp.status != 200:
                    return None
                ack = await resp.text()
            return json.loads(_b64url_decode(ack.split(".")[1])).get("key_expires_at")
        except Exception as e:  # noqa: BLE001
            log.warning("[%s] status learn error: %s", device_id, e)
            return None

    async def _ensure_key(self, device_id: str) -> _KeyState:
        """Re-register/roll the device's key if it's new (no expiry yet) or within
        the rotation lead of expiry. Failures keep the current key (retry next burst)."""
        def _due(state: _KeyState) -> bool:
            # A key with an unknown expiry is NOT auto-rotated — we learn its expiry
            # via status first (below). Only a key genuinely near expiry rotates.
            return state.expires_at is not None and \
                time.time() >= (state.expires_at - self._cfg.rotate_lead_s)

        st = self._keys[device_id]
        # Fresh key (e.g. the bootstrap after a restart): learn its server expiry
        # rather than rotating. If it's not active server-side, keep it and let the
        # operator re-register — never blindly rotate (that revoked the bootstrap).
        if st.expires_at is None:
            learned = await self._learn_expiry(device_id, st)
            if learned is None:
                return st
            st = _KeyState(st.private_key, st.kid, float(learned))
            self._keys[device_id] = st
        if not _due(st):
            return st
        lock = self._rotate_locks.setdefault(device_id, asyncio.Lock())
        async with lock:
            # Re-check under the lock: a concurrent caller may have just rotated,
            # so we don't rotate again (and revoke the brand-new key).
            st = self._keys[device_id]
            if not _due(st):
                return st
            now = time.time()
            try:
                new_pk = new_keypair()
                payload = {
                    "device_id": device_id,
                    "new_public_key_jwk": public_key_to_jwk(new_pk),
                    "requested_ttl_s": self._cfg.rotate_ttl_s,
                    "nonce": str(uuid.uuid4()),
                }
                header = {"alg": "ES256", "typ": "rotate", "kid": st.kid}
                req = sign_compact(st.private_key, header,
                                   json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
                assert self._session is not None
                async with self._session.post(self._rotate_url, data=req.encode("ascii"),
                                              headers={"Content-Type": "application/jose"}) as resp:
                    if resp.status != 200:
                        log.warning("[%s] rotate failed %s (keeping current key)", device_id, resp.status)
                        return st
                    ack = await resp.text()
                # key_expires_at from the Azure-signed ACK (sim trusts 200 + TLS).
                ack_payload = json.loads(_b64url_decode(ack.split(".")[1]))
                new_exp = float(ack_payload.get("key_expires_at") or (now + self._cfg.rotate_ttl_s))
                new_state = _KeyState(new_pk, kid_for(new_pk), new_exp)
                self._keys[device_id] = new_state
                log.info("[%s] rotated: new kid=%s… expires in %.0fs",
                         device_id, new_state.kid[:12], new_exp - now)
                return new_state
            except Exception as e:  # noqa: BLE001 — never let rotation break the burst loop
                log.warning("[%s] rotate error (keeping current key): %s", device_id, e)
                return st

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
        if device_id not in self._keys:
            raise RuntimeError(f"no signing key for {device_id}")
        st = await self._ensure_key(device_id)

        jws = burst_jws(
            st.private_key, st.kid, device_id=device_id, message_id=str(uuid.uuid4()),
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
            return str(captured_ms).encode()

    @property
    def _soh_url(self) -> str:
        return self._cfg.url.replace("/v1/bursts", "/v1/soh")

    async def send_soh(self, device_id: str, soh: dict) -> None:
        """Signed SoH over the data plane (the IoT-twin replacement) — sign the SoH
        with the device's current key and POST /v1/soh. Best-effort; never raises."""
        if device_id not in self._keys or self._session is None:
            log.warning("[%s] soh skipped (no key / no session)", device_id)
            return
        try:
            st = await self._ensure_key(device_id)
            payload = {"v": 1, "type": "soh", "device_id": device_id,
                       "captured_ms": int(time.time() * 1000), **soh}
            header = {"alg": "ES256", "typ": "soh", "kid": st.kid}
            jws = sign_compact(st.private_key, header,
                               json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
            headers = {"Content-Type": "application/jose"}
            if self._cfg.token:
                headers["Authorization"] = f"Bearer {self._cfg.token}"
            async with self._session.post(self._soh_url, data=jws.encode("ascii"),
                                          headers=headers) as resp:
                if resp.status not in (200, 202):
                    log.warning("[%s] soh post %s -> %s", device_id, self._soh_url,
                                (await resp.text())[:160])
                else:
                    log.info("[%s] soh posted ok", device_id)
        except Exception as e:  # noqa: BLE001 — SoH must never break the sim loop
            log.warning("[%s] soh error: %s", device_id, e)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
