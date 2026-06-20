"""Key expiry + rotation tests (registry + verifier + Rickhouse rotate)."""

from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from ingest.enrollment import ChallengeStore, EnrollmentService
from ingest.registry import (
    STATUS_ACTIVE,
    STATUS_REVOKED,
    CachedKeyResolver,
    InMemoryDeviceRegistry,
)
from ingest.signing import (
    DeviceSignatureVerifier,
    kid_for_public_key,
    public_key_to_jwk,
    sign_compact,
)
from ingest.verify import BurstVerifier, ExpiredKeyError, InactiveKeyError

from .conftest import make_burst_jws

DEVICE = "BLANTONS-001"
AUDIO = b"flac-rotation-test"


def _reg_with_key(jwk, kid, *, expires_at=None):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("otp", DEVICE)
    reg.redeem_otp("otp", kid=kid, device_id=DEVICE, public_key_jwk=jwk,
                   expires_at=expires_at, attestation_level="sim")
    return reg


# --- registry / verifier expiry --------------------------------------------


def test_verifier_rejects_expired_key(vectors, private_key, device_id):
    # key already expired (expires_at in the past)
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("otp", device_id)
    kid = "KID-EXP"
    reg.redeem_otp("otp", kid=kid, device_id=device_id,
                   public_key_jwk=vectors["public_key_jwk"], expires_at=1.0)
    v = BurstVerifier(CachedKeyResolver(reg, clock=lambda: 0.0))
    jws = make_burst_jws(private_key, kid=kid, device_id=device_id, audio=AUDIO)
    with pytest.raises(ExpiredKeyError):
        v.verify(jws, AUDIO)


def test_registry_rotate_revokes_old_activates_new(vectors):
    jwk = vectors["public_key_jwk"]
    reg = _reg_with_key(jwk, "KID-OLD")
    new = ec.generate_private_key(ec.SECP256R1()).public_key()
    new_kid = kid_for_public_key(new)
    reg.rotate(DEVICE, new_kid=new_kid, public_key_jwk=public_key_to_jwk(new),
               expires_at=9999999999.0)
    assert reg.active_kid_for_device(DEVICE) == new_kid
    assert reg.resolve("KID-OLD").status == STATUS_REVOKED
    assert reg.resolve(new_kid).status == STATUS_ACTIVE
    assert reg.accepts_kid(DEVICE, new_kid) and not reg.accepts_kid(DEVICE, "KID-OLD")


# --- Rickhouse rotate endpoint logic ---------------------------------------


@pytest.fixture
def azure_key():
    return ec.generate_private_key(ec.SECP256R1())


def _service(reg, azure_key, *, key_ttl_s=7200):
    return EnrollmentService(reg, ChallengeStore(clock=lambda: 0.0), azure_key,
                             key_ttl_s=key_ttl_s, clock=lambda: 1000.0)


def _rotate_request(old_priv, *, device_id, new_pub, requested_ttl_s=None):
    old_kid = kid_for_public_key(old_priv.public_key())
    payload = {"device_id": device_id, "new_public_key_jwk": public_key_to_jwk(new_pub)}
    if requested_ttl_s is not None:
        payload["requested_ttl_s"] = requested_ttl_s
    header = {"alg": "ES256", "typ": "rotate", "kid": old_kid}
    return sign_compact(old_priv, header, json.dumps(payload, separators=(",", ":"),
                                                     sort_keys=True).encode())


def test_rotate_signed_by_current_key_succeeds(azure_key):
    old = ec.generate_private_key(ec.SECP256R1())
    old_kid = kid_for_public_key(old.public_key())
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("otp", DEVICE)
    reg.redeem_otp("otp", kid=old_kid, device_id=DEVICE,
                   public_key_jwk=public_key_to_jwk(old.public_key()), expires_at=2000.0)
    svc = _service(reg, azure_key)

    new = ec.generate_private_key(ec.SECP256R1())
    new_kid = kid_for_public_key(new.public_key())
    req = _rotate_request(old, device_id=DEVICE, new_pub=new.public_key(), requested_ttl_s=7200)
    result = svc.rotate(req)

    assert result.status == "rotated" and result.kid == new_kid
    assert reg.active_kid_for_device(DEVICE) == new_kid
    assert reg.resolve(old_kid).status == STATUS_REVOKED
    # ACK is Azure-signed and carries the new key_expires_at (now=1000 + 7200).
    ack = DeviceSignatureVerifier().verify_compact(result.response_jws, azure_key.public_key())
    p = ack.payload_json()
    assert p["status"] == "rotated" and p["kid"] == new_kid
    assert p["key_expires_at"] == 1000 + 7200


def test_rotate_not_signed_by_active_key_rejected(azure_key):
    # A request signed by a key that isn't the device's active key must fail.
    real = ec.generate_private_key(ec.SECP256R1())
    real_kid = kid_for_public_key(real.public_key())
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("otp", DEVICE)
    reg.redeem_otp("otp", kid=real_kid, device_id=DEVICE,
                   public_key_jwk=public_key_to_jwk(real.public_key()))
    svc = _service(reg, azure_key)

    attacker = ec.generate_private_key(ec.SECP256R1())
    new = ec.generate_private_key(ec.SECP256R1())
    req = _rotate_request(attacker, device_id=DEVICE, new_pub=new.public_key())
    from ingest.enrollment import RequestError
    with pytest.raises(RequestError):
        svc.rotate(req)


def test_rotate_ttl_clamped_to_policy(azure_key):
    old = ec.generate_private_key(ec.SECP256R1())
    old_kid = kid_for_public_key(old.public_key())
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("otp", DEVICE)
    reg.redeem_otp("otp", kid=old_kid, device_id=DEVICE,
                   public_key_jwk=public_key_to_jwk(old.public_key()))
    svc = _service(reg, azure_key, key_ttl_s=7200)
    new = ec.generate_private_key(ec.SECP256R1())
    # device asks for a year; server clamps to its 7200 policy
    req = _rotate_request(old, device_id=DEVICE, new_pub=new.public_key(),
                          requested_ttl_s=31_536_000)
    result = svc.rotate(req)
    new_kid = kid_for_public_key(new.public_key())
    assert reg.resolve(new_kid).expires_at == 1000 + 7200
