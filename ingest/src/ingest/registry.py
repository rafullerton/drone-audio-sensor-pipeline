"""Device identity registry — two-model, with a hot-path key cache.

Implements §7 of the signing plan: keys are looked up by `kid`, but a `device_id`
slot recurs across replacement/rotation, so "exactly one active key per slot" is
enforced by a slot record, not by kid uniqueness alone.

    device_slots : device_id -> {active_kid, pending_kid}   (the slot state machine)
    device_keys  : kid       -> KeyRecord                   (per-key facts)

OTP redemption is an atomic conditional write: the first valid `kid` to present an
OTP wins the slot; the same OTP + a different `kid` is an incident. The in-memory
implementation here is the reference/local-dev/test impl (a single asyncio loop
makes its check-then-set atomic); a Cosmos impl performs the same logic with a
conditional/ETag write and is swapped in behind [DeviceRegistry].

[CachedKeyResolver] is the hot-path wrapper: the verifier resolves the JWS `kid`
through it so steady-state verification is an in-memory cache hit, not a registry
round-trip (the data->detect latency floor is sacred). Revocation propagates
within the cache TTL, or instantly via [CachedKeyResolver.invalidate].
"""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass
from typing import Callable, Protocol

from cryptography.hazmat.primitives.asymmetric import ec

from .signing import jwk_to_public_key

STATUS_ACTIVE = "active"
STATUS_PENDING = "pending"
STATUS_REVOKED = "revoked"


class RegistryError(Exception):
    pass


class OtpError(RegistryError):
    pass


class OtpIncident(OtpError):
    """Same OTP redeemed by a different kid — a relay/clone race (§2)."""


@dataclass(frozen=True)
class KeyRecord:
    kid: str
    device_id: str
    public_key: ec.EllipticCurvePublicKey
    status: str
    attestation_level: str = "unknown"
    expires_at: float | None = None   # epoch seconds; None = no time-based expiry
    enrolled_at: float | None = None  # epoch seconds; when this key was registered/rotated-in
    site: str = ""                    # assigned by server at enrollment from OTP record

    def is_expired(self, now: float) -> bool:
        return self.expires_at is not None and now >= self.expires_at


@dataclass
class _Slot:
    device_id: str
    active_kid: str | None = None
    pending_kid: str | None = None
    site: str | None = None


class DeviceRegistry(Protocol):
    def resolve(self, kid: str) -> KeyRecord | None: ...
    def active_kid_for_device(self, device_id: str) -> str | None: ...


def _otp_hash(otp: str) -> str:
    return hashlib.sha256(otp.encode("utf-8")).hexdigest()


class InMemoryDeviceRegistry:
    """Reference two-model registry. Atomic within a single asyncio loop."""

    def __init__(self) -> None:
        self._slots: dict[str, _Slot] = {}
        self._keys: dict[str, KeyRecord] = {}
        # otp_hash -> {"site", "consumed_by", "assigned_device_id"}
        self._otps: dict[str, dict] = {}
        # site -> next sequence number (1-based)
        self._site_seq: dict[str, int] = {}

    # --- enrollment ---------------------------------------------------------

    def issue_otp(self, otp: str, site: str) -> None:
        """Issue a site-scoped OTP (admin op). Device ID is assigned at redemption."""
        self._otps[_otp_hash(otp)] = {"site": site, "consumed_by": None, "assigned_device_id": None}

    def _next_device_id(self, site: str) -> str:
        from .codewords import codeword_for
        seq = self._site_seq.get(site, 0) + 1
        self._site_seq[site] = seq
        return f"{codeword_for(site)}-{seq:03d}"

    def redeem_otp(
        self,
        otp: str,
        *,
        kid: str,
        public_key_jwk: dict,
        attestation_level: str = "unknown",
        expires_at: float | None = None,
        enrolled_at: float | None = None,
    ) -> KeyRecord:
        """Atomic conditional redemption (§2): first kid wins the slot; same OTP +
        same kid is idempotent; same OTP + different kid raises [OtpIncident].
        Site and device ID are both assigned server-side from the OTP record."""
        h = _otp_hash(otp)
        rec_otp = self._otps.get(h)
        if rec_otp is None:
            raise OtpError("unknown or expired OTP")
        site = rec_otp["site"]
        consumed = rec_otp["consumed_by"]
        if consumed is not None:
            if consumed == kid:
                return self._keys[kid]  # idempotent retry
            raise OtpIncident(f"OTP already consumed by a different kid ({consumed})")

        device_id = self._next_device_id(site)
        rec_otp["consumed_by"] = kid
        rec_otp["assigned_device_id"] = device_id
        record = KeyRecord(
            kid=kid, device_id=device_id,
            public_key=jwk_to_public_key(public_key_jwk),
            status=STATUS_ACTIVE, attestation_level=attestation_level,
            expires_at=expires_at, enrolled_at=enrolled_at,
            site=site,
        )
        self._keys[kid] = record
        slot = self._slots.setdefault(device_id, _Slot(device_id=device_id, site=site))
        slot.active_kid = kid
        return record

    def rotate(
        self,
        device_id: str,
        *,
        new_kid: str,
        public_key_jwk: dict,
        expires_at: float | None = None,
        enrolled_at: float | None = None,
        attestation_level: str = "unknown",
    ) -> KeyRecord:
        """Roll the device's key: the new key becomes active and the outgoing key
        is REVOKED. The device waits for the rotate ACK before switching, so the
        sub-second window is negligible (and shadow never drops). The caller
        (Rickhouse) has already proven continuity (the rotate request was signed by
        the current active key)."""
        slot = self._slots.get(device_id)
        if slot is None or slot.active_kid is None:
            raise RegistryError("cannot rotate a slot with no active key")
        old = slot.active_kid
        record = KeyRecord(
            kid=new_kid, device_id=device_id,
            public_key=jwk_to_public_key(public_key_jwk),
            status=STATUS_ACTIVE, attestation_level=attestation_level,
            expires_at=expires_at, enrolled_at=enrolled_at,
        )
        self._keys[new_kid] = record
        if old and old in self._keys:
            self._keys[old] = self._replace_status(self._keys[old], STATUS_REVOKED)
        slot.active_kid = new_kid
        slot.pending_kid = None
        return record

    def accepts_kid(self, device_id: str, kid: str) -> bool:
        """True if kid is the slot's active OR pending (overlap) key."""
        slot = self._slots.get(device_id)
        return slot is not None and kid in (slot.active_kid, slot.pending_kid)

    # --- rotation state machine --------------------------------------------

    def stage_pending(self, device_id: str, *, new_kid: str, public_key_jwk: dict,
                      attestation_level: str = "unknown") -> None:
        slot = self._slots.get(device_id)
        if slot is None or slot.active_kid is None:
            raise RegistryError("cannot rotate a slot with no active key")
        self._keys[new_kid] = KeyRecord(
            kid=new_kid, device_id=device_id,
            public_key=jwk_to_public_key(public_key_jwk),
            status=STATUS_PENDING, attestation_level=attestation_level,
        )
        slot.pending_kid = new_kid

    def activate_pending(self, device_id: str) -> None:
        """Promote pending -> active and revoke the old key (after the device has
        confirmed uptake; the caller enforces that ordering)."""
        slot = self._slots.get(device_id)
        if slot is None or slot.pending_kid is None:
            raise RegistryError("no pending key to activate")
        old, new = slot.active_kid, slot.pending_kid
        self._keys[new] = self._replace_status(self._keys[new], STATUS_ACTIVE)
        if old is not None and old in self._keys:
            self._keys[old] = self._replace_status(self._keys[old], STATUS_REVOKED)
        slot.active_kid, slot.pending_kid = new, None

    def revoke(self, kid: str) -> None:
        rec = self._keys.get(kid)
        if rec is None:
            return
        self._keys[kid] = self._replace_status(rec, STATUS_REVOKED)
        slot = self._slots.get(rec.device_id)
        if slot is not None and slot.active_kid == kid:
            slot.active_kid = None

    # --- reads (hot path) ---------------------------------------------------

    def resolve(self, kid: str) -> KeyRecord | None:
        return self._keys.get(kid)

    def active_kid_for_device(self, device_id: str) -> str | None:
        slot = self._slots.get(device_id)
        return slot.active_kid if slot else None

    @staticmethod
    def _replace_status(rec: KeyRecord, status: str) -> KeyRecord:
        return KeyRecord(rec.kid, rec.device_id, rec.public_key, status,
                         rec.attestation_level, rec.expires_at, rec.enrolled_at, rec.site)


class CachedKeyResolver:
    """Hot-path resolver: caches `kid -> KeyRecord` with a TTL so steady-state
    verification never hits the backing registry. Positive and negative results
    are both cached (negative with a shorter TTL so a freshly-enrolled device is
    picked up quickly while still absorbing junk-kid floods)."""

    def __init__(
        self,
        registry: DeviceRegistry,
        ttl_s: float = 60.0,
        negative_ttl_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        self._ttl = ttl_s
        self._neg_ttl = negative_ttl_s
        self._clock = clock
        self._cache: dict[str, tuple[float, KeyRecord | None]] = {}

    def resolve(self, kid: str) -> KeyRecord | None:
        now = self._clock()
        hit = self._cache.get(kid)
        if hit is not None and hit[0] > now:
            return hit[1]
        record = self._registry.resolve(kid)
        ttl = self._ttl if record is not None else self._neg_ttl
        self._cache[kid] = (now + ttl, record)
        return record

    def active_kid_for_device(self, device_id: str) -> str | None:
        # Slot binding is not cached: it changes on rotation and is read once per
        # burst alongside the (cached) key, which is the expensive part.
        return self._registry.active_kid_for_device(device_id)

    def accepts_kid(self, device_id: str, kid: str) -> bool:
        # Active OR pending (rotation overlap). Not cached — see above.
        return self._registry.accepts_kid(device_id, kid)

    def invalidate(self, kid: str) -> None:
        self._cache.pop(kid, None)
