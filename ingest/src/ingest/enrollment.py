"""Enrollment service: challenge -> register -> Azure-signed status (§2).

The three-case model from the plan:

  * Case 1 (batch / device-bound OTP): a valid OTP auto-accepts -> slot active.
  * Case 2/3 (no/invalid OTP): lands in a pending queue for human review; never
    auto-accepts.

What this module does, in order, on register:

  1. read the enrolling key from the (self-signed) request and VERIFY the request
     signature with it — proof the caller holds the private key;
  2. recompute `kid = SHA-256(SPKI)` and require it to match header + payload;
  3. consume a fresh, single-use challenge (binds the request to a server nonce);
  4. verify attestation (pluggable — see [AttestationVerifier]) and record level;
  5. atomically redeem the device-bound OTP -> bind `kid -> device_id` (active),
     or queue pending (no OTP) / reject (OTP incident);
  6. return an **Azure-signed** status response the phone verifies before trusting.

NOT YET (tracked in the plan): JWE-wrapping the OTP so a relay can't read it
(here the OTP rides inside the TLS-protected request); real Google-root
attestation verification (PermissiveAttestationVerifier only records the declared
level); the Easy-Auth-gated admin OTP-issuance API.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

from cryptography.hazmat.primitives.asymmetric import ec

from .registry import InMemoryDeviceRegistry, OtpError, OtpIncident
from .signing import (
    DeviceSignatureVerifier,
    SignatureError,
    b64url_decode,
    jwk_to_public_key,
    kid_for_public_key,
    sign_compact,
)

STATUS_ACTIVE = "active"
STATUS_PENDING = "pending"
STATUS_REJECTED = "rejected"


class EnrollmentError(Exception):
    pass


class ChallengeError(EnrollmentError):
    pass


class RequestError(EnrollmentError):
    pass


class ChallengeStore:
    """Issues short-lived, single-use challenges. In-memory (per-replica) here;
    a Redis/Cosmos-backed store is the multi-replica production form."""

    def __init__(self, ttl_s: float = 300.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_s
        self._clock = clock
        self._store: dict[str, float] = {}

    def issue(self) -> tuple[str, float]:
        challenge = secrets.token_urlsafe(32)
        self._store[challenge] = self._clock() + self._ttl
        return challenge, self._ttl

    def consume(self, challenge: str) -> None:
        expiry = self._store.pop(challenge, None)
        if expiry is None:
            raise ChallengeError("unknown or already-used challenge")
        if expiry < self._clock():
            raise ChallengeError("challenge expired")


class AttestationVerifier(Protocol):
    def verify(self, attestation: dict | None, *, challenge: str,
               public_key_jwk: dict) -> str: ...


class PermissiveAttestationVerifier:
    """Placeholder: records the declared security level WITHOUT proving hardware
    backing. The real impl verifies the Google attestation root + challenge
    binding + app-signing identity (plan §7); swap it in behind this Protocol."""

    def verify(self, attestation, *, challenge, public_key_jwk) -> str:
        return str((attestation or {}).get("security_level", "unknown"))


@dataclass
class EnrollmentResult:
    status: str
    response_jws: str
    device_id: str
    kid: str


@dataclass
class EnrollmentService:
    registry: InMemoryDeviceRegistry
    challenges: ChallengeStore
    azure_signing_key: ec.EllipticCurvePrivateKey
    attestation: AttestationVerifier = field(default_factory=PermissiveAttestationVerifier)
    config_version: int = 1
    status_ttl_s: int = 3600
    clock: Callable[[], float] = time.time
    _sig: DeviceSignatureVerifier = field(default_factory=DeviceSignatureVerifier, init=False)
    _pending: list[dict] = field(default_factory=list, init=False)

    # --- challenge ----------------------------------------------------------

    def issue_challenge(self) -> tuple[str, float]:
        return self.challenges.issue()

    # --- register -----------------------------------------------------------

    def register(self, request_jws: str) -> EnrollmentResult:
        header, payload = self._verify_self_signed(request_jws)
        kid = kid_for_public_key(jwk_to_public_key(payload["public_key_jwk"]))
        if kid != header.get("kid") or kid != payload.get("kid"):
            raise RequestError("kid does not match the public key / header")

        # Bind to the server nonce (single-use). Do this before any slot writes.
        self.challenges.consume(str(payload.get("challenge", "")))

        level = self.attestation.verify(
            payload.get("attestation"),
            challenge=str(payload["challenge"]),
            public_key_jwk=payload["public_key_jwk"],
        )

        device_id = str(payload["device_id"])
        otp = str(payload.get("otp", ""))
        request_nonce = str(payload["challenge"])

        try:
            self.registry.redeem_otp(
                otp, kid=kid, device_id=device_id,
                public_key_jwk=payload["public_key_jwk"], attestation_level=level,
            )
            status = STATUS_ACTIVE
        except OtpIncident:
            # Same OTP, different kid — a relay/clone race. Reject + record.
            status = STATUS_REJECTED
            self._record_pending(device_id, kid, level, reason="otp_incident")
        except OtpError:
            # No valid device-bound OTP -> manual-review queue (case 3).
            status = STATUS_PENDING
            self._record_pending(device_id, kid, level, reason="no_valid_otp")

        return EnrollmentResult(
            status=status,
            response_jws=self._sign_status(kid, device_id, status, request_nonce),
            device_id=device_id,
            kid=kid,
        )

    # --- status -------------------------------------------------------------

    def status(self, request_jws: str) -> EnrollmentResult:
        header, payload = self._verify_self_signed(request_jws)
        kid = kid_for_public_key(jwk_to_public_key(payload["public_key_jwk"]))
        record = self.registry.resolve(kid)
        if record is not None and self.registry.active_kid_for_device(record.device_id) == kid:
            status, device_id = STATUS_ACTIVE, record.device_id
        else:
            pending = next((p for p in self._pending if p["kid"] == kid), None)
            if pending is None:
                raise RequestError("unknown kid")
            status, device_id = STATUS_PENDING, pending["device_id"]
        nonce = str(payload.get("challenge", ""))
        return EnrollmentResult(status, self._sign_status(kid, device_id, status, nonce),
                                device_id, kid)

    def pending(self) -> list[dict]:
        return list(self._pending)

    # --- internals ----------------------------------------------------------

    def _verify_self_signed(self, request_jws: str) -> tuple[dict, dict]:
        """Verify the request is signed by the key it carries (proof of possession)."""
        try:
            header = self._sig.parse_header(request_jws)
            payload_b64 = request_jws.split(".")[1]
            payload = json.loads(b64url_decode(payload_b64))
        except (SignatureError, ValueError, KeyError, IndexError, UnicodeDecodeError) as exc:
            raise RequestError(f"malformed enrollment request: {exc}") from exc
        if "public_key_jwk" not in payload or "device_id" not in payload:
            raise RequestError("request missing public_key_jwk / device_id")
        try:
            public_key = jwk_to_public_key(payload["public_key_jwk"])
            self._sig.verify_compact(request_jws, public_key)
        except SignatureError as exc:
            raise RequestError(f"request not self-signed by its key: {exc}") from exc
        return header, payload

    def _sign_status(self, kid: str, device_id: str, status: str, request_nonce: str) -> str:
        now = int(self.clock())
        azure_kid = kid_for_public_key(self.azure_signing_key.public_key())
        header = {"alg": "ES256", "typ": "azure-config", "kid": azure_kid}
        payload = {
            "request_id": secrets.token_urlsafe(12),
            "kid": kid,
            "device_id": device_id,
            "status": status,
            "request_nonce": request_nonce,
            "issued_at": now,
            "expires_at": now + self.status_ttl_s,
            "config_version": self.config_version,
        }
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        return sign_compact(self.azure_signing_key, header, body)

    def _record_pending(self, device_id: str, kid: str, level: str, *, reason: str) -> None:
        self._pending.append(
            {"device_id": device_id, "kid": kid, "attestation_level": level,
             "reason": reason, "first_seen": int(self.clock())}
        )
