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
    site: str = ""


@dataclass
class EnrollmentService:
    registry: InMemoryDeviceRegistry
    challenges: ChallengeStore
    azure_signing_key: ec.EllipticCurvePrivateKey
    attestation: AttestationVerifier = field(default_factory=PermissiveAttestationVerifier)
    config_version: int = 1
    status_ttl_s: int = 3600
    # Key validity policy: a registered/rotated key expires after this many
    # seconds (server-authoritative). The device may REQUEST shorter, never longer
    # (clamped). 0 = no expiry.
    key_ttl_s: int = 7200
    # Operational config source (the IoT-twin-`desired` replacement). Called with a
    # device_id, returns {capture_enabled, soh_interval_s, config_version, ...};
    # None => defaults (capture on). The admin writes this store; the device reads
    # it (Azure-signed) via /v1/device-config.
    config_provider: Callable[[str], dict] | None = None
    # Persistent pending-enrollment queue (admin "accept phones" page). None => the
    # in-memory list only (tests). A CosmosPendingStore in production.
    pending_store: object | None = None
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

        otp = str(payload.get("otp", ""))
        request_nonce = str(payload["challenge"])
        now = self.clock()
        expires_at = self._key_expiry(now, payload.get("requested_ttl_s"))

        device_id = ""
        site = ""
        key_expires_at = None
        try:
            record = self.registry.redeem_otp(
                otp, kid=kid,
                public_key_jwk=payload["public_key_jwk"], attestation_level=level,
                expires_at=expires_at, enrolled_at=now,
            )
            device_id = record.device_id
            site = record.site
            status = STATUS_ACTIVE
            key_expires_at = expires_at
        except OtpIncident:
            status = STATUS_REJECTED
            self._record_pending("", kid, level, reason="otp_incident", payload=payload)
        except OtpError:
            # No valid OTP -> manual-review queue; site assigned by admin at approval.
            status = STATUS_PENDING
            self._record_pending("", kid, level, reason="no_valid_otp", payload=payload)

        return EnrollmentResult(
            status=status,
            response_jws=self._sign_status(kid, device_id, status, request_nonce, key_expires_at),
            device_id=device_id,
            kid=kid,
            site=site,
        )

    # --- rotate -------------------------------------------------------------

    def rotate(self, request_jws: str) -> EnrollmentResult:
        """Roll a device's key. The request is a JWS signed by the device's CURRENT
        active key (continuity proof); its payload carries the NEW public key. The
        new key becomes active with a fresh expiry; the old is revoked. Returns an
        Azure-signed ACK with the new `key_expires_at` the device must verify before
        switching to the new key."""
        # The request is signed by the OLD (current active) key — verify with the
        # OLD public key resolved from the registry by the header kid (continuity).
        try:
            header = self._sig.parse_header(request_jws)
        except SignatureError as exc:
            raise RequestError(f"malformed rotate request: {exc}") from exc
        old_kid = header.get("kid")
        if not old_kid:
            raise RequestError("rotate request missing kid")
        old = self.registry.resolve(old_kid)
        if old is None or old.status != STATUS_ACTIVE:
            raise RequestError("rotate must be signed by an active key")
        device_id = old.device_id
        if self.registry.active_kid_for_device(device_id) != old_kid:
            raise RequestError("signing key is not the device's current active key")
        try:
            verified = self._sig.verify_compact(request_jws, old.public_key)
        except SignatureError as exc:
            raise RequestError(f"rotate not signed by the current key: {exc}") from exc
        payload = verified.payload_json()
        if str(payload.get("device_id", device_id)) != device_id:
            raise RequestError("rotate device_id mismatch")
        if "new_public_key_jwk" not in payload:
            raise RequestError("rotate missing new_public_key_jwk")

        new_jwk = payload["new_public_key_jwk"]
        new_kid = kid_for_public_key(jwk_to_public_key(new_jwk))
        now = self.clock()
        expires_at = self._key_expiry(now, payload.get("requested_ttl_s"))
        self.registry.rotate(
            device_id, new_kid=new_kid, public_key_jwk=new_jwk,
            expires_at=expires_at, enrolled_at=now, attestation_level=old.attestation_level,
        )
        return EnrollmentResult(
            status="rotated",
            response_jws=self._sign_status(new_kid, device_id, "rotated",
                                           str(payload.get("nonce", "")), expires_at),
            device_id=device_id, kid=new_kid, site=old.site,
        )

    def _key_expiry(self, now: float, requested_ttl_s) -> float | None:
        """Server policy with device-may-request-shorter clamping."""
        if not self.key_ttl_s:
            return None
        ttl = self.key_ttl_s
        try:
            req = float(requested_ttl_s)
            if req > 0:
                ttl = min(ttl, req)  # device may shorten, never extend
        except (TypeError, ValueError):
            pass
        return now + ttl

    # --- status -------------------------------------------------------------

    def status(self, request_jws: str) -> EnrollmentResult:
        header, payload = self._verify_self_signed(request_jws)
        kid = kid_for_public_key(jwk_to_public_key(payload["public_key_jwk"]))
        record = self.registry.resolve(kid)
        key_expires_at = None
        if record is not None and self.registry.active_kid_for_device(record.device_id) == kid:
            status, device_id, site = STATUS_ACTIVE, record.device_id, record.site
            key_expires_at = record.expires_at
        else:
            pending = next((p for p in self._pending if p["kid"] == kid), None)
            if pending is None and self.pending_store is not None:
                pending = self.pending_store.get(kid)
            if pending is None:
                raise RequestError("unknown kid")
            status, device_id, site = STATUS_PENDING, pending.get("device_id", ""), pending.get("site", "")
        nonce = str(payload.get("challenge", ""))
        return EnrollmentResult(status, self._sign_status(kid, device_id, status, nonce, key_expires_at),
                                device_id, kid, site)

    def device_config(self, request_jws: str) -> EnrollmentResult:
        """Return the device's Azure-signed operational config — the IoT-twin
        `desired` replacement (capture on/off, SoH cadence, config version). The
        request must be signed by the device's ACTIVE key; the response is signed
        by the Azure key the device pins, so a tampered config is rejected."""
        _, payload = self._verify_self_signed(request_jws)
        kid = kid_for_public_key(jwk_to_public_key(payload["public_key_jwk"]))
        record = self.registry.resolve(kid)
        if record is None or self.registry.active_kid_for_device(record.device_id) != kid:
            raise RequestError("unknown or inactive kid")
        device_id = record.device_id
        site = record.site
        nonce = str(payload.get("nonce", payload.get("challenge", "")))
        cfg = (self.config_provider(device_id) if self.config_provider else {}) or {}
        return EnrollmentResult(
            "config", self._sign_config(kid, device_id, cfg, nonce, record.expires_at),
            device_id, kid, site)

    def _sign_config(self, kid: str, device_id: str, cfg: dict, request_nonce: str,
                     key_expires_at: float | None) -> str:
        now = int(self.clock())
        azure_kid = kid_for_public_key(self.azure_signing_key.public_key())
        header = {"alg": "ES256", "typ": "azure-config", "kid": azure_kid}
        payload = {
            "request_id": secrets.token_urlsafe(12),
            "device_id": device_id,
            "kid": kid,
            "capture_enabled": bool(cfg.get("capture_enabled", True)),
            "soh_interval_s": int(cfg.get("soh_interval_s", 60)),
            "config_version": int(cfg.get("config_version", self.config_version)),
            # Cloud kiosk toggle (Gen 3.48+): default true (fail-safe to kiosk) so a
            # config that omits it never drops lock-task on the fleet.
            "kiosk_enabled": bool(cfg.get("kiosk_enabled", True)),
            "request_nonce": request_nonce,
            "issued_at": now,
            "expires_at": now + self.status_ttl_s,
        }
        if key_expires_at is not None:
            payload["key_expires_at"] = int(key_expires_at)
        # OTA descriptor + remote command (wipe/reboot) ride the same Azure-signed
        # config — the IoT-twin-OTA + C2D replacement. Pass through verbatim; the
        # device compares the OTA version itself and dedups a command by its id.
        ota = cfg.get("ota")
        if isinstance(ota, dict) and ota.get("version_code"):
            payload["ota"] = {k: ota[k] for k in ("version_code", "url", "sha256") if k in ota}
        command = cfg.get("command")
        if isinstance(command, dict) and command.get("id") and command.get("action"):
            payload["command"] = {"id": str(command["id"]), "action": str(command["action"])}
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        return sign_compact(self.azure_signing_key, header, body)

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
        if "public_key_jwk" not in payload:
            raise RequestError("request missing public_key_jwk")
        try:
            public_key = jwk_to_public_key(payload["public_key_jwk"])
            self._sig.verify_compact(request_jws, public_key)
        except SignatureError as exc:
            raise RequestError(f"request not self-signed by its key: {exc}") from exc
        return header, payload

    def _sign_status(self, kid: str, device_id: str, status: str,
                     request_nonce: str, key_expires_at: float | None = None) -> str:
        # Site is deliberately NOT returned to the phone — it is server-authoritative
        # (derived from the device-id codeword); a captured phone must not learn or
        # assert its site/mission. The phone only needs its device_id + key state.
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
        if key_expires_at is not None:
            payload["key_expires_at"] = int(key_expires_at)
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        return sign_compact(self.azure_signing_key, header, body)

    def _record_pending(self, site: str, kid: str, level: str, *, reason: str,
                        payload: dict | None = None) -> None:
        self._pending.append(
            {"site": site, "kid": kid, "attestation_level": level,
             "reason": reason, "first_seen": int(self.clock())}
        )
        if self.pending_store is not None:
            p = payload or {}
            self.pending_store.record(
                kid=kid, site=site, attestation_level=level, reason=reason,
                public_key_jwk=p.get("public_key_jwk", {}),
                model=str(p.get("model", "")), app_version=str(p.get("app_version", "")),
                # WHICH software handshook ("gauger" / "bonded"), self-reported in the
                # same vocabulary as the SoH `monitorType`. A version string alone only
                # implies the app by naming convention.
                monitor_type=str(p.get("monitor_type", "")),
            )
