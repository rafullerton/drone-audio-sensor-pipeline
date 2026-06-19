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


def test_otp_redeem_binds_slot(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", "GRANITE-004")
    rec = reg.redeem_otp("OTP-1", kid="KID-A", device_id="GRANITE-004", public_key_jwk=jwk)
    assert rec.status == STATUS_ACTIVE
    assert reg.active_kid_for_device("GRANITE-004") == "KID-A"
    assert reg.resolve("KID-A").device_id == "GRANITE-004"


def test_otp_same_kid_idempotent(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", "GRANITE-004")
    reg.redeem_otp("OTP-1", kid="KID-A", device_id="GRANITE-004", public_key_jwk=jwk)
    again = reg.redeem_otp("OTP-1", kid="KID-A", device_id="GRANITE-004", public_key_jwk=jwk)
    assert again.kid == "KID-A"


def test_otp_second_kid_is_incident(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", "GRANITE-004")
    reg.redeem_otp("OTP-1", kid="KID-A", device_id="GRANITE-004", public_key_jwk=jwk)
    with pytest.raises(OtpIncident):
        reg.redeem_otp("OTP-1", kid="KID-B", device_id="GRANITE-004", public_key_jwk=jwk)


def test_otp_unknown_and_wrong_slot_rejected(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", "GRANITE-004")
    with pytest.raises(OtpError):
        reg.redeem_otp("NOPE", kid="K", device_id="GRANITE-004", public_key_jwk=jwk)
    with pytest.raises(OtpError):
        reg.redeem_otp("OTP-1", kid="K", device_id="OTHER", public_key_jwk=jwk)


def test_rotation_state_machine(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", "GRANITE-004")
    reg.redeem_otp("OTP-1", kid="KID-OLD", device_id="GRANITE-004", public_key_jwk=jwk)
    reg.stage_pending("GRANITE-004", new_kid="KID-NEW", public_key_jwk=jwk)
    # Pending key is known but NOT the active key yet.
    assert reg.active_kid_for_device("GRANITE-004") == "KID-OLD"
    assert reg.resolve("KID-NEW").status != STATUS_ACTIVE
    reg.activate_pending("GRANITE-004")
    assert reg.active_kid_for_device("GRANITE-004") == "KID-NEW"
    assert reg.resolve("KID-NEW").status == STATUS_ACTIVE
    assert reg.resolve("KID-OLD").status == STATUS_REVOKED  # old revoked after handoff


def test_revoke_clears_active(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", "GRANITE-004")
    reg.redeem_otp("OTP-1", kid="KID-A", device_id="GRANITE-004", public_key_jwk=jwk)
    reg.revoke("KID-A")
    assert reg.resolve("KID-A").status == STATUS_REVOKED
    assert reg.active_kid_for_device("GRANITE-004") is None


def test_cache_serves_then_expires(jwk):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", "GRANITE-004")
    reg.redeem_otp("OTP-1", kid="KID-A", device_id="GRANITE-004", public_key_jwk=jwk)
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
    reg.issue_otp("OTP-1", "GRANITE-004")
    reg.redeem_otp("OTP-1", kid="KID-A", device_id="GRANITE-004", public_key_jwk=jwk)
    resolver = CachedKeyResolver(reg, ttl_s=60, clock=lambda: 1000.0)
    assert resolver.resolve("KID-A").status == STATUS_ACTIVE
    reg.revoke("KID-A")
    resolver.invalidate("KID-A")
    assert resolver.resolve("KID-A").status == STATUS_REVOKED


def test_negative_result_cached(jwk):
    reg = InMemoryDeviceRegistry()
    resolver = CachedKeyResolver(reg, ttl_s=60, negative_ttl_s=5, clock=lambda: 1000.0)
    assert resolver.resolve("UNKNOWN") is None
