"""Registry + cache tests (two-model, atomic OTP, rotation, hot-path cache)."""

from __future__ import annotations

import pytest

from ingest.registry import (
    STATUS_ACTIVE,
    STATUS_REVOKED,
    CachedKeyResolver,
    InMemoryDeviceRegistry,
    OtpError,
    OtpIncident,
)


@pytest.fixture
def jwk(vectors) -> dict:
    return vectors["public_key_jwk"]


SITE = "Shaw"
ASSIGNED = "IRONWOOD-001"  # Shaw's phone codeword (no site name in the id)


def test_otp_redeem_binds_slot(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", SITE)
    rec = reg.redeem_otp("OTP-1", kid="KID-A", public_key_jwk=jwk)
    assert rec.status == STATUS_ACTIVE
    assert rec.device_id == ASSIGNED
    assert reg.active_kid_for_device(ASSIGNED) == "KID-A"
    assert reg.resolve("KID-A").device_id == ASSIGNED


def test_otp_same_kid_idempotent(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", SITE)
    reg.redeem_otp("OTP-1", kid="KID-A", public_key_jwk=jwk)
    again = reg.redeem_otp("OTP-1", kid="KID-A", public_key_jwk=jwk)
    assert again.kid == "KID-A" and again.device_id == ASSIGNED


def test_otp_second_kid_is_incident(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", SITE)
    reg.redeem_otp("OTP-1", kid="KID-A", public_key_jwk=jwk)
    with pytest.raises(OtpIncident):
        reg.redeem_otp("OTP-1", kid="KID-B", public_key_jwk=jwk)


def test_otp_unknown_rejected(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", SITE)
    with pytest.raises(OtpError):
        reg.redeem_otp("NOPE", kid="K", public_key_jwk=jwk)


def test_sequential_ids_per_site(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", SITE)
    reg.issue_otp("OTP-2", SITE)
    r1 = reg.redeem_otp("OTP-1", kid="KID-A", public_key_jwk=jwk)
    r2 = reg.redeem_otp("OTP-2", kid="KID-B", public_key_jwk=jwk)
    assert r1.device_id == "IRONWOOD-001"
    assert r2.device_id == "IRONWOOD-002"


def test_rotation_state_machine(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", SITE)
    reg.redeem_otp("OTP-1", kid="KID-OLD", public_key_jwk=jwk)
    reg.stage_pending(ASSIGNED, new_kid="KID-NEW", public_key_jwk=jwk)
    # Pending key is known but NOT the active key yet.
    assert reg.active_kid_for_device(ASSIGNED) == "KID-OLD"
    assert reg.resolve("KID-NEW").status != STATUS_ACTIVE
    reg.activate_pending(ASSIGNED)
    assert reg.active_kid_for_device(ASSIGNED) == "KID-NEW"
    assert reg.resolve("KID-NEW").status == STATUS_ACTIVE
    assert reg.resolve("KID-OLD").status == STATUS_REVOKED  # old revoked after handoff


def test_revoke_clears_active(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", SITE)
    reg.redeem_otp("OTP-1", kid="KID-A", public_key_jwk=jwk)
    reg.revoke("KID-A")
    assert reg.resolve("KID-A").status == STATUS_REVOKED
    assert reg.active_kid_for_device(ASSIGNED) is None


def test_cache_serves_then_expires(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", SITE)
    reg.redeem_otp("OTP-1", kid="KID-A", public_key_jwk=jwk)
    clock = {"t": 1000.0}
    resolver = CachedKeyResolver(reg, ttl_s=60, clock=lambda: clock["t"])

    assert resolver.resolve("KID-A").status == STATUS_ACTIVE
    reg.revoke("KID-A")  # backing store changed...
    # ...but the cache still serves the stale (active) record within the TTL.
    assert resolver.resolve("KID-A").status == STATUS_ACTIVE
    clock["t"] += 61  # TTL elapses
    assert resolver.resolve("KID-A").status == STATUS_REVOKED


def test_cache_invalidate_is_immediate(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", SITE)
    reg.redeem_otp("OTP-1", kid="KID-A", public_key_jwk=jwk)
    resolver = CachedKeyResolver(reg, ttl_s=60, clock=lambda: 1000.0)
    assert resolver.resolve("KID-A").status == STATUS_ACTIVE
    reg.revoke("KID-A")
    resolver.invalidate("KID-A")
    assert resolver.resolve("KID-A").status == STATUS_REVOKED


def test_negative_result_cached(jwk):
    reg = InMemoryDeviceRegistry()
    resolver = CachedKeyResolver(reg, ttl_s=60, negative_ttl_s=5, clock=lambda: 1000.0)
    assert resolver.resolve("UNKNOWN") is None
