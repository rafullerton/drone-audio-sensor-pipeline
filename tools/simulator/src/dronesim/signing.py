"""Barrel Proof signing for the simulator (matches `ingest/signing.py`).

The sim is software, not Android Keystore, so it holds per-device P-256 private
keys (the `sim-signing-keys` secret) and signs each burst manifest as an ES256
compact JWS — byte-compatible with what the Bonded phone produces and what the
Azure verifier checks. `attestation_level=sim` in the registry marks these as
software/test keys (no hardware attestation).
"""

from __future__ import annotations

import base64
import hashlib
import json

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

_COORD = 32  # P-256


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sha256_b64url(data: bytes) -> str:
    return b64url(hashlib.sha256(data).digest())


def load_private_key(pem: str) -> ec.EllipticCurvePrivateKey:
    return serialization.load_pem_private_key(pem.encode("utf-8"), password=None)


def kid_for(private_key: ec.EllipticCurvePrivateKey) -> str:
    spki = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return b64url(hashlib.sha256(spki).digest())


def public_key_to_jwk(private_key: ec.EllipticCurvePrivateKey) -> dict:
    n = private_key.public_key().public_numbers()
    return {"kty": "EC", "crv": "P-256",
            "x": b64url(n.x.to_bytes(_COORD, "big")),
            "y": b64url(n.y.to_bytes(_COORD, "big"))}


def new_keypair() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _der_to_jose(der: bytes) -> bytes:
    r, s = decode_dss_signature(der)
    return r.to_bytes(_COORD, "big") + s.to_bytes(_COORD, "big")


def sign_compact(private_key: ec.EllipticCurvePrivateKey, header: dict, payload: bytes) -> str:
    protected = b64url(json.dumps(header, separators=(",", ":"), sort_keys=True).encode())
    body = b64url(payload)
    signing_input = f"{protected}.{body}".encode("ascii")
    der = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    return f"{protected}.{body}.{b64url(_der_to_jose(der))}"


def burst_jws(
    private_key: ec.EllipticCurvePrivateKey,
    kid: str,
    *,
    device_id: str,
    message_id: str,
    boot_id: str,
    sequence: int,
    captured_ms: int,
    sample_rate: int,
    duration_ms: int,
    codec: str,
    latitude: float | None,
    longitude: float | None,
    altitude: float | None,
    audio_sha256: str,
) -> str:
    """Build + sign the burst manifest -> compact JWS (the `X-Device-JWS` value)."""
    manifest: dict = {
        "v": 1, "type": "audio_burst", "device_id": device_id,
        "message_id": message_id, "boot_id": boot_id, "sequence": sequence,
        "captured_ms": captured_ms, "sample_rate": sample_rate,
        "duration_ms": duration_ms, "codec": codec, "audio_sha256": audio_sha256,
    }
    if latitude is not None:
        manifest["latitude"] = latitude
    if longitude is not None:
        manifest["longitude"] = longitude
    if altitude is not None:
        manifest["altitude"] = altitude
    header = {"alg": "ES256", "typ": "device-jws", "kid": kid, "schema": "audio_burst"}
    return sign_compact(private_key, header, json.dumps(manifest, separators=(",", ":"),
                                                        sort_keys=True).encode())
