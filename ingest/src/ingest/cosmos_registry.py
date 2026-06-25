"""Cosmos-backed device registry (the production form of registry.py's two-model).

Mirrors [InMemoryDeviceRegistry] over two Cosmos containers:

  * slots container (partition `/device_id`): the slot doc (`id = device_id`) plus
    the OTP docs (`id = "otp:<sha256(otp)>"`) — co-partitioned by device_id so a
    slot and its OTPs live together.
  * keys container (partition `/kid`): one doc per key (`id = kid`).

**Atomicity (plan §2/§7).** The OTP doc is the claim gate: redemption flips its
`consumed_by` from null -> kid with an **ETag-guarded conditional replace**
(`IfNotModified`), so exactly one kid can win even under concurrency; a 412 means
someone else won (re-read decides idempotent-retry vs incident). The key + slot
writes are idempotent follow-ons keyed off the winning claim, so a crash between
steps is recovered by the same kid retrying. Cross-doc *transactional* atomicity
isn't needed: the single ETag flip is the linearization point.

Container I/O is behind [ContainerLike] so the redemption/rotation logic is
unit-tested against a fake with real ETag semantics; only [AzureCosmosContainer]
touches the azure-cosmos SDK (lazily imported, so this module loads without it).

NOT integration-tested here (no Cosmos emulator in this environment) — the logic
is covered against the fake; the live SDK adapter needs an emulator/dev account
pass before production. See tests/test_cosmos_registry.py.
"""

from __future__ import annotations

import hashlib
from typing import Protocol

from .registry import (
    STATUS_ACTIVE,
    STATUS_PENDING,
    STATUS_REVOKED,
    KeyRecord,
    OtpError,
    OtpIncident,
    RegistryError,
)
from .signing import jwk_to_public_key


def _otp_hash(otp: str) -> str:
    return hashlib.sha256(otp.encode("utf-8")).hexdigest()


class PreconditionFailed(Exception):
    """ETag mismatch on a conditional replace (Cosmos 412)."""


class ContainerLike(Protocol):
    def read(self, item_id: str, partition_key: str) -> dict | None: ...
    def upsert(self, doc: dict) -> dict: ...
    def create(self, doc: dict) -> dict: ...
    def replace_if_match(self, item_id: str, partition_key: str, doc: dict, etag: str) -> dict: ...


class AzureCosmosContainer:
    """Adapter over an azure-cosmos ContainerProxy (lazy import keeps the SDK
    optional for tests). Translates not-found -> None and 412 -> PreconditionFailed."""

    def __init__(self, container) -> None:  # azure.cosmos ContainerProxy
        self._c = container

    def read(self, item_id: str, partition_key: str) -> dict | None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError
        try:
            return self._c.read_item(item=item_id, partition_key=partition_key)
        except CosmosResourceNotFoundError:
            return None

    def upsert(self, doc: dict) -> dict:
        return self._c.upsert_item(body=doc)

    def create(self, doc: dict) -> dict:
        return self._c.create_item(body=doc)

    def replace_if_match(self, item_id: str, partition_key: str, doc: dict, etag: str) -> dict:
        from azure.core import MatchConditions
        from azure.cosmos.exceptions import CosmosAccessConditionFailedError
        try:
            return self._c.replace_item(
                item=item_id, body=doc, etag=etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except CosmosAccessConditionFailedError as exc:
            raise PreconditionFailed() from exc


class CosmosDeviceRegistry:
    def __init__(self, slots: ContainerLike, keys: ContainerLike) -> None:
        self._slots = slots
        self._keys = keys

    @classmethod
    def from_clients(cls, slots_container, keys_container) -> "CosmosDeviceRegistry":
        """Build from two azure-cosmos ContainerProxy objects."""
        return cls(AzureCosmosContainer(slots_container), AzureCosmosContainer(keys_container))

    # --- enrollment ---------------------------------------------------------

    def issue_otp(self, otp: str, site: str) -> None:
        """Bind an OTP to a site. Device ID is assigned at redemption.

        OTP docs are partitioned by their own hash (device_id = "_otp:<hash>") so
        redeem_otp can locate them with just the OTP — no site needed at read time.
        """
        h = _otp_hash(otp)
        self._slots.upsert({
            "id": f"otp:{h}", "device_id": f"_otp:{h}",
            "type": "otp", "site": site, "consumed_by": None, "assigned_device_id": None,
        })

    def _claim_device_id(self, site: str) -> str:
        """Atomically increment per-site counter and return next <CODEWORD>-<seq> ID.
        The site name is never embedded — each site maps to one codeword.

        NOTE (reuse): this OTP/Knox path does a naive +1 and does NOT yet verify
        the name was never used (it shares the `_counter:<site>` doc with the admin
        approval path, which now scans forward past retired ids via Redis + the
        audio archive — see admin/repos/pending.py `_device_id_ever_used`). This
        path is Knox-auto-accept only and not live; give it the same durable check
        before deploying Knox enrollment. Until then, never reset the counter doc.
        """
        from .codewords import codeword_for
        cw = codeword_for(site)
        site_pk = f"_site:{site}"
        counter_id = f"_counter:{site}"
        for _ in range(10):
            doc = self._slots.read(counter_id, site_pk)
            if doc is None:
                seq = 1
                try:
                    self._slots.create({
                        "id": counter_id, "device_id": site_pk,
                        "type": "counter", "site": site, "seq": seq,
                    })
                    return f"{cw}-{seq:03d}"
                except Exception:
                    continue  # lost creation race; retry read
            else:
                seq = doc.get("seq", 0) + 1
                doc["seq"] = seq
                try:
                    self._slots.replace_if_match(counter_id, site_pk, doc, doc["_etag"])
                    return f"{cw}-{seq:03d}"
                except PreconditionFailed:
                    continue  # lost increment race; retry read
        raise RegistryError(f"failed to claim device ID for site {site!r}")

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
        h = _otp_hash(otp)
        otp_id = f"otp:{h}"
        otp_pk = f"_otp:{h}"   # OTP docs self-partition by their hash (no site needed)
        doc = self._slots.read(otp_id, otp_pk)
        if doc is None:
            raise OtpError("unknown or expired OTP")
        site = doc.get("site", "")

        consumed = doc.get("consumed_by")
        extra = {"attestation_level": attestation_level,
                 "expires_at": expires_at, "enrolled_at": enrolled_at}
        if consumed == kid:
            device_id = doc.get("assigned_device_id") or self._claim_device_id(site)
            return self._ensure_bound(kid, device_id, site, public_key_jwk, extra)
        if consumed is not None:
            raise OtpIncident(f"OTP already consumed by a different kid ({consumed})")

        # Atomic claim: flip consumed_by null -> kid, guarded by the doc ETag.
        doc["consumed_by"] = kid
        try:
            self._slots.replace_if_match(otp_id, otp_pk, doc, doc["_etag"])
        except PreconditionFailed:
            fresh = self._slots.read(otp_id, otp_pk) or {}
            winner = fresh.get("consumed_by")
            if winner == kid:
                pass
            elif winner is None:
                raise OtpError("OTP claim lost a race; retry") from None
            else:
                raise OtpIncident(f"OTP already consumed by a different kid ({winner})") from None

        device_id = self._claim_device_id(site)
        doc2 = self._slots.read(otp_id, otp_pk)
        if doc2 is not None and doc2.get("assigned_device_id") is None:
            doc2["assigned_device_id"] = device_id
            try:
                self._slots.replace_if_match(otp_id, otp_pk, doc2, doc2["_etag"])
            except PreconditionFailed:
                pass

        return self._ensure_bound(kid, device_id, site, public_key_jwk, extra)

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
        """New key active; outgoing key REVOKED (device waits for the ACK before
        switching, so the gap is negligible and shadow never drops)."""
        slot = self._slots.read(device_id, device_id)
        if slot is None or not slot.get("active_kid"):
            raise RegistryError("cannot rotate a slot with no active key")
        old = slot.get("active_kid")
        self._keys.upsert({
            "id": new_kid, "kid": new_kid, "device_id": device_id, "status": STATUS_ACTIVE,
            "public_key_jwk": public_key_jwk, "attestation_level": attestation_level,
            "expires_at": expires_at, "enrolled_at": enrolled_at,
        })
        if old:
            self._set_status(old, STATUS_REVOKED)
        slot["active_kid"] = new_kid
        slot["pending_kid"] = None
        self._slots.upsert(slot)
        return self._record_from(self._keys.read(new_kid, new_kid))

    def accepts_kid(self, device_id: str, kid: str) -> bool:
        slot = self._slots.read(device_id, device_id)
        return slot is not None and kid in (slot.get("active_kid"), slot.get("pending_kid"))

    def _ensure_bound(self, kid, device_id, site, jwk, extra: dict) -> KeyRecord:
        """Idempotent follow-on: write the key doc + point the slot at it."""
        self._keys.upsert({
            "id": kid, "kid": kid, "device_id": device_id, "site": site,
            "status": STATUS_ACTIVE, "public_key_jwk": jwk, **extra,
        })
        slot = self._slots.read(device_id, device_id) or {
            "id": device_id, "device_id": device_id, "type": "slot", "pending_kid": None,
        }
        slot["active_kid"] = kid
        slot.setdefault("type", "slot")
        self._slots.upsert(slot)
        return self._record_from(self._keys.read(kid, kid))

    # --- rotation -----------------------------------------------------------

    def stage_pending(self, device_id: str, *, new_kid: str, public_key_jwk: dict,
                      attestation_level: str = "unknown") -> None:
        slot = self._slots.read(device_id, device_id)
        if slot is None or not slot.get("active_kid"):
            raise RegistryError("cannot rotate a slot with no active key")
        self._keys.upsert({
            "id": new_kid, "kid": new_kid, "device_id": device_id,
            "status": STATUS_PENDING, "public_key_jwk": public_key_jwk,
            "attestation_level": attestation_level,
        })
        slot["pending_kid"] = new_kid
        self._slots.upsert(slot)

    def activate_pending(self, device_id: str) -> None:
        slot = self._slots.read(device_id, device_id)
        if slot is None or not slot.get("pending_kid"):
            raise RegistryError("no pending key to activate")
        old, new = slot.get("active_kid"), slot["pending_kid"]
        self._set_status(new, STATUS_ACTIVE)
        if old:
            self._set_status(old, STATUS_REVOKED)
        slot["active_kid"], slot["pending_kid"] = new, None
        self._slots.upsert(slot)

    def revoke(self, kid: str) -> None:
        doc = self._keys.read(kid, kid)
        if doc is None:
            return
        self._set_status(kid, STATUS_REVOKED)
        slot = self._slots.read(doc["device_id"], doc["device_id"])
        if slot is not None and slot.get("active_kid") == kid:
            slot["active_kid"] = None
            self._slots.upsert(slot)

    # --- reads (hot path goes through CachedKeyResolver) ---------------------

    def resolve(self, kid: str) -> KeyRecord | None:
        doc = self._keys.read(kid, kid)
        return self._record_from(doc) if doc is not None else None

    def active_kid_for_device(self, device_id: str) -> str | None:
        slot = self._slots.read(device_id, device_id)
        return slot.get("active_kid") if slot else None

    # --- helpers ------------------------------------------------------------

    def _set_status(self, kid: str, status: str) -> None:
        doc = self._keys.read(kid, kid)
        if doc is not None:
            doc["status"] = status
            self._keys.upsert(doc)

    @staticmethod
    def _record_from(doc: dict) -> KeyRecord:
        return KeyRecord(
            kid=doc["kid"],
            device_id=doc["device_id"],
            public_key=jwk_to_public_key(doc["public_key_jwk"]),
            status=doc["status"],
            attestation_level=doc.get("attestation_level", "unknown"),
            expires_at=doc.get("expires_at"),
            enrolled_at=doc.get("enrolled_at"),
            site=doc.get("site", ""),
        )
