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


def _resolver(vectors, device_id):
    reg = InMemoryDeviceRegistry()
    reg.issue_otp("OTP-1", device_id)
    reg.redeem_otp("OTP-1", kid=KID, device_id=device_id,
                   public_key_jwk=vectors["public_key_jwk"])
    return CachedKeyResolver(reg, clock=lambda: 0.0)


def _client(cfg, resolver, sink):
    return TestClient(create_app(cfg=cfg, resolver=resolver, sink=sink))


def test_signed_burst_accepted_and_uses_verified_fields(vectors, private_key, device_id):
    cfg = Config()
    cfg.verify_signature = True
    sink = FakeSink()
    jws = make_burst_jws(private_key, kid=KID, device_id=device_id, audio=BODY)
    with _client(cfg, _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY, headers={"X-Device-JWS": jws})
    assert r.status_code == 202
    assert r.json()["verified"] is True
    assert len(sink.verified) == 1
    pub = sink.verified[0]
    assert pub["device_id"] == device_id  # from the signed manifest, not a header
    assert pub["kid"] == KID
    assert pub["message_id"] == "msg-0001"
    assert pub["site_label"] == "Patrick" or pub["site_label"] == ""  # server-stamped


def test_tampered_body_rejected_401(vectors, private_key, device_id):
    cfg = Config()
    cfg.verify_signature = True
    sink = FakeSink()
    jws = make_burst_jws(private_key, kid=KID, device_id=device_id, audio=BODY)
    with _client(cfg, _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY + b"X", headers={"X-Device-JWS": jws})
    assert r.status_code == 401
    assert not sink.verified


def test_unsigned_rejected_when_required(vectors, device_id):
    cfg = Config()
    cfg.verify_signature = True
    cfg.require_signature = True
    sink = FakeSink()
    with _client(cfg, _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY, headers={"x-device-id": device_id})
    assert r.status_code == 401


def test_unsigned_allowed_during_transition(vectors, device_id):
    cfg = Config()
    cfg.verify_signature = True
    cfg.require_signature = False
    sink = FakeSink()
    with _client(cfg, _resolver(vectors, device_id), sink) as c:
        r = c.post("/v1/bursts", content=BODY, headers={"x-device-id": device_id})
    assert r.status_code == 202
    assert r.json()["verified"] is False
    assert len(sink.unsigned) == 1
