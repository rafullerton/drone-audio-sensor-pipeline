"""Verifier tests for the device-signing crypto spine.

Shares fixed vectors with the Kotlin `Es256JwsTest` (the same
`device_signing_vectors.json`) so a JWS the device produces and what Azure
verifies are provably the same format.
"""

from __future__ import annotations

import base64
import json
import pathlib

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ingest.signing import (
    BadSignatureError,
    DeviceSignatureVerifier,
    MalformedJwsError,
    UnsupportedAlgError,
    jwk_to_public_key,
    kid_for_spki,
    sign_compact,
)

VECTORS_PATH = (
    pathlib.Path(__file__).resolve().parents[2]
    / "test-vectors"
    / "device_signing_vectors.json"
)


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@pytest.fixture(scope="module")
def vectors() -> dict:
    return json.loads(VECTORS_PATH.read_text())


@pytest.fixture(scope="module")
def public_key(vectors) -> ec.EllipticCurvePublicKey:
    return jwk_to_public_key(vectors["public_key_jwk"])


@pytest.fixture(scope="module")
def private_key(vectors) -> ec.EllipticCurvePrivateKey:
    return serialization.load_der_private_key(
        _b64url_decode(vectors["private_key_pkcs8_b64url"]), password=None
    )


@pytest.fixture(scope="module")
def verifier() -> DeviceSignatureVerifier:
    return DeviceSignatureVerifier()


@pytest.mark.parametrize("case", ["burst", "soh"])
def test_committed_jws_verifies(vectors, public_key, verifier, case):
    jws = vectors["cases"][case]["jws_compact"]
    result = verifier.verify_compact(jws, public_key)
    assert result.header["alg"] == "ES256"
    assert result.header["kid"] == vectors["kid"]
    assert result.payload_json() == vectors["cases"][case]["payload"]


def test_kid_matches_spki(vectors):
    spki = _b64url_decode(vectors["public_key_spki_b64url"])
    assert kid_for_spki(spki) == vectors["kid"]


def test_parse_header_reads_kid_without_verifying(vectors, verifier):
    jws = vectors["cases"]["burst"]["jws_compact"]
    header = verifier.parse_header(jws)
    assert header["kid"] == vectors["kid"]


def test_tampered_payload_rejected(vectors, public_key, verifier):
    with pytest.raises(BadSignatureError):
        verifier.verify_compact(vectors["tampered_jws"], public_key)


def test_wrong_key_rejected(vectors, verifier):
    other = ec.generate_private_key(ec.SECP256R1()).public_key()
    with pytest.raises(BadSignatureError):
        verifier.verify_compact(vectors["cases"]["burst"]["jws_compact"], other)


def test_non_es256_alg_rejected(private_key, public_key, verifier):
    # A structurally valid JWS but with a disallowed alg in the header.
    jws = sign_compact(private_key, {"alg": "none"}, b'{"x":1}')
    with pytest.raises(UnsupportedAlgError):
        verifier.verify_compact(jws, public_key)


@pytest.mark.parametrize("bad", ["onlyonepart", "two.parts", "a.b.c.d"])
def test_malformed_compact_rejected(bad, public_key, verifier):
    with pytest.raises(MalformedJwsError):
        verifier.verify_compact(bad, public_key)


def test_round_trip_sign_then_verify(private_key, public_key, verifier, vectors):
    header = {"alg": "ES256", "kid": vectors["kid"], "schema": "audio_burst"}
    payload = b'{"hello":"world","n":42}'
    jws = sign_compact(private_key, header, payload)
    result = verifier.verify_compact(jws, public_key)
    assert result.payload == payload
