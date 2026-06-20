"""Enrollment service + endpoint tests (challenge / register / status)."""

from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from ingest.app import create_app
from ingest.config import Config
from ingest.enrollment import (
    ChallengeError,
    ChallengeStore,
    EnrollmentService,
    RequestError,
    STATUS_ACTIVE,
    STATUS_PENDING,
    STATUS_REJECTED,
)
from ingest.registry import InMemoryDeviceRegistry
from ingest.signing import (
    DeviceSignatureVerifier,
    kid_for_public_key,
    public_key_to_jwk,
    sign_compact,
)

DEVICE = "GRANITE-004"


def _device_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def make_request(priv, *, device_id, otp, challenge, attestation=None, extra=None):
    pub = priv.public_key()
    kid = kid_for_public_key(pub)
    payload = {
        "device_id": device_id,
        "otp": otp,
        "challenge": challenge,
        "kid": kid,
        "public_key_jwk": public_key_to_jwk(pub),
    }
    if attestation is not None:
        payload["attestation"] = attestation
    if extra:
        payload.update(extra)
    header = {"alg": "ES256", "typ": "enroll", "kid": kid}
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return sign_compact(priv, header, body)


@pytest.fixture
def azure_key():
    return ec.generate_private_key(ec.SECP256R1())


@pytest.fixture
def service(azure_key):
    reg = InMemoryDeviceRegistry()
    return EnrollmentService(reg, ChallengeStore(clock=lambda: 0.0), azure_key, clock=lambda: 1000.0)


def _verify_response(jws: str, azure_key) -> dict:
    res = DeviceSignatureVerifier().verify_compact(jws, azure_key.public_key())
    return res.payload_json()


def test_valid_otp_auto_accepts(service, azure_key):
    service.registry.issue_otp("OTP-1", DEVICE)
    challenge, _ = service.issue_challenge()
    priv = _device_key()
    req = make_request(priv, device_id=DEVICE, otp="OTP-1", challenge=challenge)

    result = service.register(req)
    assert result.status == STATUS_ACTIVE
    assert service.registry.active_kid_for_device(DEVICE) == kid_for_public_key(priv.public_key())

    payload = _verify_response(result.response_jws, azure_key)
    assert payload["status"] == STATUS_ACTIVE
    assert payload["device_id"] == DEVICE
    assert payload["request_nonce"] == challenge
    assert payload["config_version"] == 1
    assert payload["expires_at"] > payload["issued_at"]


def test_no_otp_goes_pending(service):
    challenge, _ = service.issue_challenge()
    req = make_request(_device_key(), device_id=DEVICE, otp="WRONG", challenge=challenge)
    result = service.register(req)
    assert result.status == STATUS_PENDING
    assert service.registry.active_kid_for_device(DEVICE) is None
    assert len(service.pending()) == 1


def test_same_otp_different_kid_rejected(service):
    service.registry.issue_otp("OTP-1", DEVICE)
    c1, _ = service.issue_challenge()
    service.register(make_request(_device_key(), device_id=DEVICE, otp="OTP-1", challenge=c1))
    # A second, DIFFERENT key tries the same OTP -> incident -> rejected.
    c2, _ = service.issue_challenge()
    result = service.register(make_request(_device_key(), device_id=DEVICE, otp="OTP-1", challenge=c2))
    assert result.status == STATUS_REJECTED


def test_challenge_single_use(service):
    service.registry.issue_otp("OTP-1", DEVICE)
    challenge, _ = service.issue_challenge()
    priv = _device_key()
    service.register(make_request(priv, device_id=DEVICE, otp="OTP-1", challenge=challenge))
    # Reusing the same challenge must fail.
    with pytest.raises(ChallengeError):
        service.register(make_request(_device_key(), device_id=DEVICE, otp="OTP-1", challenge=challenge))


def test_unknown_challenge_rejected(service):
    req = make_request(_device_key(), device_id=DEVICE, otp="OTP-1", challenge="never-issued")
    with pytest.raises(ChallengeError):
        service.register(req)


def test_request_not_self_signed_rejected(service):
    # Sign the request with key A but claim key B's public key in the payload.
    service.registry.issue_otp("OTP-1", DEVICE)
    challenge, _ = service.issue_challenge()
    a, b = _device_key(), _device_key()
    pub_b = b.public_key()
    payload = {
        "device_id": DEVICE, "otp": "OTP-1", "challenge": challenge,
        "kid": kid_for_public_key(pub_b), "public_key_jwk": public_key_to_jwk(pub_b),
    }
    header = {"alg": "ES256", "typ": "enroll", "kid": kid_for_public_key(pub_b)}
    forged = sign_compact(a, header, json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    with pytest.raises(RequestError):
        service.register(forged)


def test_status_reports_active(service):
    service.registry.issue_otp("OTP-1", DEVICE)
    challenge, _ = service.issue_challenge()
    priv = _device_key()
    service.register(make_request(priv, device_id=DEVICE, otp="OTP-1", challenge=challenge))
    # Status request signed by the now-active key.
    status_req = make_request(priv, device_id=DEVICE, otp="", challenge="")
    result = service.status(status_req)
    assert result.status == STATUS_ACTIVE


def test_device_config_signed_and_sourced(service):
    import base64

    service.registry.issue_otp("OTP-1", DEVICE)
    challenge, _ = service.issue_challenge()
    priv = _device_key()
    service.register(make_request(priv, device_id=DEVICE, otp="OTP-1", challenge=challenge))
    # Operator desired config: capture OFF, 30s SoH cadence.
    service.config_provider = lambda d: {"capture_enabled": False, "soh_interval_s": 30}
    req = make_request(priv, device_id=DEVICE, otp="", challenge="")
    result = service.device_config(req)
    assert result.status == "config" and result.device_id == DEVICE
    pb = result.response_jws.split(".")[1]
    payload = json.loads(base64.urlsafe_b64decode(pb + "=" * (-len(pb) % 4)))
    assert payload["device_id"] == DEVICE
    assert payload["capture_enabled"] is False and payload["soh_interval_s"] == 30
    assert payload["request_nonce"] == ""  # echoes request nonce/challenge


def test_device_config_defaults_capture_on(service):
    import base64

    service.registry.issue_otp("OTP-1", DEVICE)
    challenge, _ = service.issue_challenge()
    priv = _device_key()
    service.register(make_request(priv, device_id=DEVICE, otp="OTP-1", challenge=challenge))
    req = make_request(priv, device_id=DEVICE, otp="", challenge="")
    result = service.device_config(req)  # no config_provider -> defaults
    pb = result.response_jws.split(".")[1]
    payload = json.loads(base64.urlsafe_b64decode(pb + "=" * (-len(pb) % 4)))
    assert payload["capture_enabled"] is True and payload["soh_interval_s"] == 60


def test_device_config_carries_ota_and_command(service):
    import base64

    service.registry.issue_otp("OTP-1", DEVICE)
    challenge, _ = service.issue_challenge()
    priv = _device_key()
    service.register(make_request(priv, device_id=DEVICE, otp="OTP-1", challenge=challenge))
    service.config_provider = lambda d: {
        "ota": {"version_code": 25, "url": "https://blob/app-25.apk", "sha256": "abc"},
        "command": {"id": "c-1", "action": "reboot"},
    }
    req = make_request(priv, device_id=DEVICE, otp="", challenge="")
    pb = service.device_config(req).response_jws.split(".")[1]
    payload = json.loads(base64.urlsafe_b64decode(pb + "=" * (-len(pb) % 4)))
    assert payload["ota"]["version_code"] == 25 and payload["ota"]["sha256"] == "abc"
    assert payload["command"] == {"id": "c-1", "action": "reboot"}


class _FakePendingStore:
    def __init__(self): self.rows = {}
    def record(self, *, kid, **kw): self.rows[kid] = {"kid": kid, **kw}
    def get(self, kid): return self.rows.get(kid)


def test_pending_persisted_and_status_reads_store(azure_key):
    reg = InMemoryDeviceRegistry()
    store = _FakePendingStore()
    svc = EnrollmentService(reg, ChallengeStore(clock=lambda: 0.0), azure_key,
                            clock=lambda: 1000.0, pending_store=store)
    # No OTP issued -> register lands in pending and is persisted to the store.
    challenge, _ = svc.issue_challenge()
    priv = _device_key()
    res = svc.register(make_request(priv, device_id=DEVICE, otp="", challenge=challenge))
    assert res.status == STATUS_PENDING
    assert res.kid in store.rows and store.rows[res.kid]["device_id"] == DEVICE
    # A fresh service (restart) with the same store still resolves status=pending.
    svc2 = EnrollmentService(reg, ChallengeStore(clock=lambda: 0.0), azure_key,
                             clock=lambda: 1000.0, pending_store=store)
    c2, _ = svc2.issue_challenge()
    st = svc2.status(make_request(priv, device_id=DEVICE, otp="", challenge=c2))
    assert st.status == STATUS_PENDING


# --- endpoint tests --------------------------------------------------------


class _NoopSink:
    async def connect(self):
        pass

    async def close(self):
        pass

    async def ping(self):
        return True

    async def set_key_state(self, *a, **k):
        pass


def _client(service):
    return TestClient(create_app(cfg=Config(), enrollment=service, sink=_NoopSink()))


def test_endpoint_challenge_then_register_active(service, azure_key):
    service.registry.issue_otp("OTP-1", DEVICE)
    with _client(service) as c:
        ch = c.post("/v1/enrollment/challenge").json()["challenge"]
        req = make_request(_device_key(), device_id=DEVICE, otp="OTP-1", challenge=ch)
        r = c.post("/v1/enrollment/register", content=req)
    assert r.status_code == 200
    payload = _verify_response(r.text, azure_key)
    assert payload["status"] == STATUS_ACTIVE


def test_endpoint_register_pending_202(service):
    with _client(service) as c:
        ch = c.post("/v1/enrollment/challenge").json()["challenge"]
        req = make_request(_device_key(), device_id=DEVICE, otp="NONE", challenge=ch)
        r = c.post("/v1/enrollment/register", content=req)
    assert r.status_code == 202


def test_endpoint_register_malformed_400(service):
    with _client(service) as c:
        r = c.post("/v1/enrollment/register", content="not-a-jws")
    assert r.status_code == 400
