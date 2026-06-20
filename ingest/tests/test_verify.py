"""BurstVerifier tests: signature + slot binding + audio integrity."""

from __future__ import annotations

import pytest

from ingest.registry import CachedKeyResolver, InMemoryDeviceRegistry
from ingest.verify import (
    AudioHashMismatch,
    BurstVerifier,
    DeviceBindingError,
    InactiveKeyError,
    RevokedKeyError,
    UnknownKeyError,
    VerificationError,
)

from .conftest import make_burst_jws

KID = "KID-A"
AUDIO = b"FAKE-FLAC-BYTES-1234567890"


@pytest.fixture
def reg(vectors, device_id):
    r = InMemoryDeviceRegistry()
    r.issue_otp("OTP-1", device_id)
    r.redeem_otp("OTP-1", kid=KID, device_id=device_id, public_key_jwk=vectors["public_key_jwk"])
    return r


@pytest.fixture
def verifier(reg):
    return BurstVerifier(CachedKeyResolver(reg, clock=lambda: 0.0))


def test_valid_burst_verifies(verifier, private_key, device_id):
    jws = make_burst_jws(private_key, kid=KID, device_id=device_id, audio=AUDIO)
    vb = verifier.verify(jws, AUDIO)
    assert vb.device_id == device_id
    assert vb.kid == KID
    assert vb.message_id == "msg-0001"
    assert vb.altitude == -16.6


def test_tampered_audio_rejected(verifier, private_key, device_id):
    jws = make_burst_jws(private_key, kid=KID, device_id=device_id, audio=AUDIO)
    with pytest.raises(AudioHashMismatch):
        verifier.verify(jws, AUDIO + b"X")  # body differs from signed hash


def test_unknown_kid_rejected(verifier, private_key, device_id):
    jws = make_burst_jws(private_key, kid="KID-UNKNOWN", device_id=device_id, audio=AUDIO)
    with pytest.raises(UnknownKeyError):
        verifier.verify(jws, AUDIO)


def test_revoked_kid_rejected(reg, private_key, device_id):
    reg.revoke(KID)
    verifier = BurstVerifier(CachedKeyResolver(reg, clock=lambda: 0.0))
    jws = make_burst_jws(private_key, kid=KID, device_id=device_id, audio=AUDIO)
    with pytest.raises(RevokedKeyError):
        verifier.verify(jws, AUDIO)


def test_device_binding_mismatch_rejected(verifier, private_key, device_id):
    # Signed device_id differs from the kid's registry binding.
    jws = make_burst_jws(private_key, kid=KID, device_id="SOMEONE-ELSE", audio=AUDIO)
    with pytest.raises(DeviceBindingError):
        verifier.verify(jws, AUDIO)


def test_pending_key_not_accepted_for_bursts(reg, vectors, private_key, device_id):
    # A staged (pending) key must not pass burst verification until activated.
    reg.stage_pending(device_id, new_kid="KID-NEW", public_key_jwk=vectors["public_key_jwk"])
    verifier = BurstVerifier(CachedKeyResolver(reg, clock=lambda: 0.0))
    jws = make_burst_jws(private_key, kid="KID-NEW", device_id=device_id, audio=AUDIO)
    with pytest.raises(InactiveKeyError):
        verifier.verify(jws, AUDIO)


def test_missing_kid_rejected(verifier):
    with pytest.raises(VerificationError):
        verifier.verify("not.a.jws", AUDIO)
