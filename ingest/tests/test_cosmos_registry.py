"""CosmosDeviceRegistry logic tests against a fake container with ETag semantics.

This exercises the redemption/rotation/resolve LOGIC (incl. the concurrent-claim
412 path). The live azure-cosmos adapter is NOT covered here (no emulator); it is
a thin translation layer over these same calls.
"""

from __future__ import annotations

import pytest

from ingest.cosmos_registry import CosmosDeviceRegistry, PreconditionFailed
from ingest.registry import (
    STATUS_ACTIVE,
    STATUS_REVOKED,
    CachedKeyResolver,
    OtpError,
    OtpIncident,
)
from ingest.verify import BurstVerifier

from .conftest import make_burst_jws

DEVICE = "GRANITE-004"


class FakeContainer:
    """In-memory Cosmos container with ETag optimistic concurrency."""

    def __init__(self, pk_field: str) -> None:
        self._pk = pk_field
        self._store: dict[tuple, dict] = {}
        self._n = 0

    def _next_etag(self) -> str:
        self._n += 1
        return f"e{self._n}"

    def read(self, item_id: str, partition_key: str) -> dict | None:
        doc = self._store.get((partition_key, item_id))
        return dict(doc) if doc is not None else None

    def upsert(self, doc: dict) -> dict:
        doc = dict(doc)
        doc["_etag"] = self._next_etag()
        self._store[(doc[self._pk], doc["id"])] = doc
        return dict(doc)

    def create(self, doc: dict) -> dict:
        if (doc[self._pk], doc["id"]) in self._store:
            raise ValueError("conflict")
        return self.upsert(doc)

    def replace_if_match(self, item_id, partition_key, doc, etag) -> dict:
        cur = self._store.get((partition_key, item_id))
        if cur is None:
            raise PreconditionFailed()
        if cur["_etag"] != etag:
            raise PreconditionFailed()
        return self.upsert(doc)


def _registry() -> CosmosDeviceRegistry:
    return CosmosDeviceRegistry(FakeContainer("device_id"), FakeContainer("kid"))


@pytest.fixture
def jwk(vectors) -> dict:
    return vectors["public_key_jwk"]


def test_redeem_binds_slot(jwk):
    reg = _registry()
    reg.issue_otp("OTP-1", DEVICE)
    rec = reg.redeem_otp("OTP-1", kid="KID-A", device_id=DEVICE, public_key_jwk=jwk)
    assert rec.status == STATUS_ACTIVE
    assert reg.active_kid_for_device(DEVICE) == "KID-A"
    assert reg.resolve("KID-A").device_id == DEVICE


def test_redeem_idempotent_same_kid(jwk):
    reg = _registry()
    reg.issue_otp("OTP-1", DEVICE)
    reg.redeem_otp("OTP-1", kid="KID-A", device_id=DEVICE, public_key_jwk=jwk)
    again = reg.redeem_otp("OTP-1", kid="KID-A", device_id=DEVICE, public_key_jwk=jwk)
    assert again.kid == "KID-A"


def test_redeem_second_kid_incident(jwk):
    reg = _registry()
    reg.issue_otp("OTP-1", DEVICE)
    reg.redeem_otp("OTP-1", kid="KID-A", device_id=DEVICE, public_key_jwk=jwk)
    with pytest.raises(OtpIncident):
        reg.redeem_otp("OTP-1", kid="KID-B", device_id=DEVICE, public_key_jwk=jwk)


def test_unknown_and_wrong_slot(jwk):
    reg = _registry()
    reg.issue_otp("OTP-1", DEVICE)
    with pytest.raises(OtpError):
        reg.redeem_otp("NOPE", kid="K", device_id=DEVICE, public_key_jwk=jwk)
    with pytest.raises(OtpError):
        reg.redeem_otp("OTP-1", kid="K", device_id="OTHER", public_key_jwk=jwk)


def test_concurrent_claim_412_resolves_to_incident(jwk):
    """A wins the ETag race between B's read and B's replace -> B sees 412, re-reads,
    finds A as the winner -> incident."""
    slots = FakeContainer("device_id")
    reg = CosmosDeviceRegistry(slots, FakeContainer("kid"))
    reg.issue_otp("OTP-1", DEVICE)

    original_replace = slots.replace_if_match
    calls = {"n": 0}

    def racing_replace(item_id, partition_key, doc, etag):
        # On B's first replace attempt, simulate A having just won, then fail B.
        if calls["n"] == 0 and doc.get("consumed_by") == "KID-B":
            calls["n"] += 1
            cur = slots.read(item_id, partition_key)
            cur["consumed_by"] = "KID-A"
            slots.upsert(cur)  # A wins, bumps etag
            raise PreconditionFailed()
        return original_replace(item_id, partition_key, doc, etag)

    slots.replace_if_match = racing_replace
    with pytest.raises(OtpIncident):
        reg.redeem_otp("OTP-1", kid="KID-B", device_id=DEVICE, public_key_jwk=jwk)


def test_rotation_state_machine(jwk):
    reg = _registry()
    reg.issue_otp("OTP-1", DEVICE)
    reg.redeem_otp("OTP-1", kid="KID-OLD", device_id=DEVICE, public_key_jwk=jwk)
    reg.stage_pending(DEVICE, new_kid="KID-NEW", public_key_jwk=jwk)
    assert reg.active_kid_for_device(DEVICE) == "KID-OLD"
    assert reg.resolve("KID-NEW").status != STATUS_ACTIVE
    reg.activate_pending(DEVICE)
    assert reg.active_kid_for_device(DEVICE) == "KID-NEW"
    assert reg.resolve("KID-OLD").status == STATUS_REVOKED


def test_revoke_clears_active(jwk):
    reg = _registry()
    reg.issue_otp("OTP-1", DEVICE)
    reg.redeem_otp("OTP-1", kid="KID-A", device_id=DEVICE, public_key_jwk=jwk)
    reg.revoke("KID-A")
    assert reg.resolve("KID-A").status == STATUS_REVOKED
    assert reg.active_kid_for_device(DEVICE) is None


def test_drop_in_for_verifier(vectors, private_key, device_id):
    """The Cosmos registry is a drop-in behind CachedKeyResolver + BurstVerifier."""
    reg = _registry()
    reg.issue_otp("OTP-1", device_id)
    kid = "KID-V"
    reg.redeem_otp("OTP-1", kid=kid, device_id=device_id,
                   public_key_jwk=vectors["public_key_jwk"])
    verifier = BurstVerifier(CachedKeyResolver(reg, clock=lambda: 0.0))
    audio = b"flac-bytes-xyz"
    jws = make_burst_jws(private_key, kid=kid, device_id=device_id, audio=audio)
    vb = verifier.verify(jws, audio)
    assert vb.device_id == device_id and vb.kid == kid
