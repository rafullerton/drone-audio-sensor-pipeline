"""End-to-end endpoint tests: /v1/bursts signature enforcement (fake sink)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ingest.app import create_app
from ingest.config import Config
from ingest.registry import CachedKeyResolver, InMemoryDeviceRegistry

from .conftest import make_burst_jws

KID = "KID-A"
BODY = b"FAKE-FLAC-BODY-abcdef"


class FakeSink:
    """Records publishes; no Redis."""

    def __init__(self):
        self.verified = []
        self.unsigned = []

    async def connect(self):  # startup hook
        pass

    async def close(self):
        pass

    async def ping(self):
        return True

    async def publish_burst_verified(self, **kw):
        self.verified.append(kw)
        return b"100-0"

    async def publish_burst(self, **kw):
        self.unsigned.append(kw)
        return b"200-0"

    async def set_key_state(self, device_id, state, expires_at=None, enrolled_at=None):
        self.keystate = (device_id, state, expires_at, enrolled_at)

    async def set_soh(self, device_id, soh):
        self.soh = (device_id, soh)


def _resolver(vectors, device_id):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", device_id)
    reg.redeem_otp("OTP-1", kid=KID, device_id=device_id,
                   public_key_jwk=vectors["public_key_jwk"])
    return CachedKeyResolver(reg, clock=lambda: 0.0)


def _client(cfg, resolver, sink):
    return TestClient(create_app(cfg=cfg, resolver=resolver, sink=sink))


def _enforce_cfg() -> Config:
    cfg = Config()
    cfg.verify_signature = True
    cfg.require_signature = True
    return cfg


def _shadow_cfg() -> Config:
    cfg = Config()
    cfg.verify_signature = True
    cfg.require_signature = False
    return cfg


# --- ENFORCE (require_signature=True) --------------------------------------


def test_enforce_signed_burst_uses_verified_fields(vectors, private_key, device_id):
    sink = FakeSink()
    jws = make_burst_jws(private_key, kid=KID, device_id=device_id, audio=BODY)
    with _client(_enforce_cfg(), _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY, headers={"X-Device-JWS": jws})
    assert r.status_code == 202 and r.json()["verified"] is True
    assert len(sink.verified) == 1  # atomic replay path
    pub = sink.verified[0]
    assert pub["device_id"] == device_id  # from the signed manifest, not a header
    assert pub["kid"] == KID and pub["message_id"] == "msg-0001"


def test_enforce_tampered_rejected_401(vectors, private_key, device_id):
    sink = FakeSink()
    jws = make_burst_jws(private_key, kid=KID, device_id=device_id, audio=BODY)
    with _client(_enforce_cfg(), _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY + b"X", headers={"X-Device-JWS": jws})
    assert r.status_code == 401 and not sink.verified


def test_enforce_unsigned_rejected_401(vectors, device_id):
    sink = FakeSink()
    with _client(_enforce_cfg(), _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY, headers={"x-device-id": device_id})
    assert r.status_code == 401


# --- SHADOW (verify on, require off): never drops -----------------------------


def test_shadow_valid_sig_stamped_verified(vectors, private_key, device_id):
    sink = FakeSink()
    jws = make_burst_jws(private_key, kid=KID, device_id=device_id, audio=BODY)
    with _client(_shadow_cfg(), _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY, headers={"X-Device-JWS": jws})
    assert r.status_code == 202 and r.json()["verified"] is True
    # Shadow uses the plain publish path (no replay enforcement) but stamps it.
    assert len(sink.unsigned) == 1 and not sink.verified
    pub = sink.unsigned[0]
    assert pub["signature_verified"] is True
    assert pub["device_id"] == device_id and pub["kid"] == KID


def test_shadow_tampered_published_unsigned_not_dropped(vectors, private_key, device_id):
    sink = FakeSink()
    jws = make_burst_jws(private_key, kid=KID, device_id=device_id, audio=BODY)
    with _client(_shadow_cfg(), _resolver(vectors, device_id), sink) as c:
        # bad signature AND no x-device-id header would 400; provide the header so
        # the unsigned fallback can publish (this is the pre-enrollment case).
        r = c.post("/v1/bursts", content=BODY + b"X",
                   headers={"X-Device-JWS": jws, "x-device-id": device_id})
    assert r.status_code == 202 and r.json()["verified"] is False
    # unsigned fallback omits the kwarg; the real sink defaults it to False.
    assert len(sink.unsigned) == 1
    assert sink.unsigned[0].get("signature_verified", False) is False


def _soh_jws(private_key, device_id):
    import json as _json
    from ingest.signing import sign_compact
    payload = {"v": 1, "type": "soh", "device_id": device_id, "captured_ms": 1,
               "battery_percent": 84, "charging": True}
    return sign_compact(private_key, {"alg": "ES256", "typ": "soh", "kid": KID},
                        _json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())


def test_soh_signed_stored(vectors, private_key, device_id):
    cfg = _shadow_cfg()
    sink = FakeSink()
    with _client(cfg, _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/soh", content=_soh_jws(private_key, device_id))
    assert r.status_code == 202 and r.json()["stored"] is True
    dev, soh = sink.soh
    assert dev == device_id and soh["battery_percent"] == 84 and soh["signature_verified"] is True


def test_soh_device_binding_rejected(vectors, private_key, device_id):
    cfg = _shadow_cfg()
    sink = FakeSink()
    with _client(cfg, _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/soh", content=_soh_jws(private_key, "SOMEONE-ELSE"))
    assert r.status_code == 401  # signed device_id != registry binding


def test_per_origin_enforce_signed_device_rejected_unsigned(vectors, device_id):
    # device_id is enforced by prefix; an unsigned burst for it is rejected.
    cfg = _shadow_cfg()
    cfg.enforce_signed_prefixes = [device_id[:4]]  # prefix of the test device id
    sink = FakeSink()
    with _client(cfg, _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY, headers={"x-device-id": device_id})
    assert r.status_code == 401 and not sink.unsigned  # enforced -> dropped


def test_per_origin_feeder_still_flows_unsigned(vectors, device_id):
    # A device NOT matching an enforce prefix (a token feeder) still flows unsigned.
    cfg = _shadow_cfg()
    cfg.enforce_signed_prefixes = ["GRANITE-"]
    sink = FakeSink()
    with _client(cfg, _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY, headers={"x-device-id": "ARGOS-SH001"})
    assert r.status_code == 202 and len(sink.unsigned) == 1


def test_shadow_unsigned_flows(vectors, device_id):
    sink = FakeSink()
    with _client(_shadow_cfg(), _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY, headers={"x-device-id": device_id})
    assert r.status_code == 202 and r.json()["verified"] is False
    assert len(sink.unsigned) == 1
