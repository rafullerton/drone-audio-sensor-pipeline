"""Shared fixtures/helpers for the device-signing tests."""

from __future__ import annotations

import base64
import hashlib
import json
import pathlib

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ingest.signing import b64url_encode, sign_compact

VECTORS_PATH = (
    pathlib.Path(__file__).resolve().parents[2]
    / "test-vectors"
    / "device_signing_vectors.json"
)


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@pytest.fixture(scope="session")
def vectors() -> dict:
    return json.loads(VECTORS_PATH.read_text())


@pytest.fixture(scope="session")
def private_key(vectors) -> ec.EllipticCurvePrivateKey:
    return serialization.load_der_private_key(
        b64url_decode(vectors["private_key_pkcs8_b64url"]), password=None
    )


@pytest.fixture(scope="session")
def device_id() -> str:
    return "GRANITE-004"


def make_burst_jws(
    private_key: ec.EllipticCurvePrivateKey,
    *,
    kid: str,
    device_id: str,
    audio: bytes,
    **overrides,
) -> str:
    """Sign a burst manifest whose audio_sha256 matches `audio`, so verification
    of a non-empty body succeeds (the committed vector hashes the empty body)."""
    payload = {
        "v": 1,
        "type": "audio_burst",
        "device_id": device_id,
        "message_id": "msg-0001",
        "boot_id": "boot-0001",
        "sequence": 1,
        "captured_ms": 1781898125123,
        "sample_rate": 16000,
        "duration_ms": 5000,
        "codec": "flac",
        "latitude": 28.27,
        "longitude": -80.73,
        "altitude": -16.6,
        "audio_sha256": b64url_encode(hashlib.sha256(audio).digest()),
    }
    payload.update(overrides)
    header = {"alg": "ES256", "typ": "device-jws", "kid": kid, "schema": "audio_burst"}
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return sign_compact(private_key, header, body)
