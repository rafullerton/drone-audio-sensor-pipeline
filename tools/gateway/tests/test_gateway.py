"""Gateway auth/validation + relay buffer tests (no real upstream needed)."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from fastapi.testclient import TestClient  # noqa: E402

from gateway.app import create_app, owner_allows  # noqa: E402
from gateway.config import Config  # noqa: E402
from gateway.relay import Relay  # noqa: E402


def test_owner_allows():
    assert owner_allows("*", "anything")
    assert owner_allows("GRANITE-003", "GRANITE-003")
    assert not owner_allows("GRANITE-003", "GRANITE-004")
    assert owner_allows("GRANITE-*", "GRANITE-004")
    assert not owner_allows("GRANITE-*", "PATRICK-004")


def _app(**env):
    for k, v in env.items():
        os.environ[f"GATEWAY_{k}"] = v
    cfg = Config()
    app = create_app(cfg)
    # Stub the relay so tests don't hit a real upstream.
    app.state.relay.enqueue = lambda h, b: True
    return TestClient(app)


def test_open_mode_accepts_202(monkeypatch):
    monkeypatch.delenv("GATEWAY_INBOUND_TOKENS", raising=False)
    c = _app(UPSTREAM_URL="https://x/v1/bursts", UPSTREAM_TOKEN="t", DEVICE_PREFIX="")
    r = c.post("/v1/bursts", headers={"x-device-id": "GRANITE-003"}, content=b"flacbytes")
    assert r.status_code == 202 and r.json()["queued"] is True


def test_inbound_auth_401_403(monkeypatch):
    c = _app(UPSTREAM_URL="https://x/v1/bursts", UPSTREAM_TOKEN="t", DEVICE_PREFIX="",
             INBOUND_TOKENS='{"good-003":"GRANITE-003"}')
    # no token -> 401
    assert c.post("/v1/bursts", headers={"x-device-id": "GRANITE-003"}, content=b"x").status_code == 401
    # valid token, wrong device -> 403
    r = c.post("/v1/bursts", headers={"authorization": "Bearer good-003", "x-device-id": "GRANITE-004"}, content=b"x")
    assert r.status_code == 403
    # valid token, right device -> 202
    r = c.post("/v1/bursts", headers={"authorization": "Bearer good-003", "x-device-id": "GRANITE-003"}, content=b"x")
    assert r.status_code == 202


def test_device_prefix_enforced(monkeypatch):
    monkeypatch.delenv("GATEWAY_INBOUND_TOKENS", raising=False)
    c = _app(UPSTREAM_URL="https://x/v1/bursts", UPSTREAM_TOKEN="t", DEVICE_PREFIX="GRANITE-")
    assert c.post("/v1/bursts", headers={"x-device-id": "PATRICK-003"}, content=b"x").status_code == 403
    assert c.post("/v1/bursts", headers={"x-device-id": "GRANITE-003"}, content=b"x").status_code == 202


def test_relay_buffer_drop_oldest():
    async def run():
        cfg = Config()
        cfg.queue_max = 2
        r = Relay(cfg)
        assert r.enqueue({"x-device-id": "a"}, b"1") is True
        assert r.enqueue({"x-device-id": "b"}, b"2") is True
        assert r.enqueue({"x-device-id": "c"}, b"3") is False   # full -> dropped oldest
        assert r.depth == 2
        assert r.metrics["received"] == 3 and r.metrics["dropped_full"] == 1
    asyncio.run(run())
