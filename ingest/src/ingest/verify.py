"""Burst-level verification: signature + identity binding + audio integrity.

Composes the crypto spine ([signing.DeviceSignatureVerifier]) with the registry
([registry.CachedKeyResolver]) to do the full §6 "verify before trusting
metadata" check on an incoming `X-Device-JWS`:

  1. read `kid` from the protected header (no verify yet);
  2. resolve the key via the cache; reject unknown / revoked / inactive;
  3. require the kid to be the device slot's ACTIVE key (slot binding);
  4. verify the ES256 signature;
  5. confirm the signed `device_id` matches the key's registry binding;
  6. recompute `audio_sha256` over the exact body and compare (constant-time).

Only after all six does the burst count as `signature_verified=True`. Any failure
raises; the caller decides 401 vs accept-unsigned based on the enforce flag.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass

from .registry import STATUS_ACTIVE, STATUS_REVOKED, CachedKeyResolver
from .signing import (
    DeviceSignatureVerifier,
    SignatureError,
    b64url_encode,
)


class VerificationError(SignatureError):
    pass


class UnknownKeyError(VerificationError):
    pass


class RevokedKeyError(VerificationError):
    pass


class InactiveKeyError(VerificationError):
    pass


class ExpiredKeyError(VerificationError):
    pass


class DeviceBindingError(VerificationError):
    pass


class AudioHashMismatch(VerificationError):
    pass


@dataclass(frozen=True)
class VerifiedBurst:
    device_id: str
    kid: str
    payload: dict
    expires_at: float | None = None
    enrolled_at: float | None = None

    def _i(self, key: str, default: int = 0) -> int:
        try:
            return int(self.payload.get(key, default))
        except (TypeError, ValueError):
            return default

    @property
    def message_id(self) -> str:
        return str(self.payload.get("message_id", ""))

    @property
    def boot_id(self) -> str:
        return str(self.payload.get("boot_id", ""))

    @property
    def sequence(self) -> int:
        return self._i("sequence")

    @property
    def captured_ms(self) -> int:
        return self._i("captured_ms")

    @property
    def sample_rate(self) -> int:
        return self._i("sample_rate", 16000)

    @property
    def duration_ms(self) -> int:
        return self._i("duration_ms", 5000)

    @property
    def codec(self) -> str:
        return str(self.payload.get("codec", "flac"))

    @property
    def latitude(self):
        return self.payload.get("latitude")

    @property
    def longitude(self):
        return self.payload.get("longitude")

    @property
    def altitude(self):
        return self.payload.get("altitude")


class BurstVerifier:
    def __init__(
        self,
        resolver: CachedKeyResolver,
        sig_verifier: DeviceSignatureVerifier | None = None,
    ) -> None:
        self._resolver = resolver
        self._sig = sig_verifier or DeviceSignatureVerifier()

    def verify_signed(self, jws_compact: str) -> VerifiedBurst:
        """Verify a signed device message WITHOUT an audio body (SoH, config) —
        the shared path: resolve kid, reject unknown/revoked/inactive/expired,
        slot binding, ES256 signature, signed device_id matches the binding."""
        try:
            header = self._sig.parse_header(jws_compact)
        except SignatureError as exc:
            raise VerificationError(f"malformed JWS: {exc}") from exc
        kid = header.get("kid")
        if not kid:
            raise VerificationError("JWS header missing kid")

        record = self._resolver.resolve(kid)
        if record is None:
            raise UnknownKeyError(f"unknown kid {kid}")
        if record.status == STATUS_REVOKED:
            raise RevokedKeyError(f"revoked kid {kid}")
        if record.status != STATUS_ACTIVE:
            raise InactiveKeyError(f"kid {kid} is {record.status}, not active")
        # Time-based expiry (server-authoritative, never trusts the device clock).
        if record.is_expired(time.time()):
            raise ExpiredKeyError(f"kid {kid} expired at {record.expires_at}")
        # Slot binding: the kid must be the device's active OR pending key — pending
        # covers the rotation overlap so in-flight old-key bursts aren't dropped
        # while the device switches to the new key.
        if not self._resolver.accepts_kid(record.device_id, kid):
            raise InactiveKeyError(f"kid {kid} is not active/pending for {record.device_id}")

        verified = self._sig.verify_compact(jws_compact, record.public_key)
        payload = verified.payload_json()
        signed_device = payload.get("device_id")
        if signed_device != record.device_id:
            raise DeviceBindingError(
                f"signed device_id {signed_device!r} != registry binding {record.device_id!r}"
            )
        return VerifiedBurst(device_id=record.device_id, kid=kid, payload=payload,
                             expires_at=record.expires_at, enrolled_at=record.enrolled_at)

    def verify(self, jws_compact: str, audio: bytes) -> VerifiedBurst:
        """Verify a burst: the signed path PLUS the audio_sha256 binding."""
        vb = self.verify_signed(jws_compact)
        expected = str(vb.payload.get("audio_sha256", ""))
        actual = b64url_encode(hashlib.sha256(audio).digest())
        if not expected or not hmac.compare_digest(expected, actual):
            raise AudioHashMismatch("audio_sha256 does not match body")
        return vb
