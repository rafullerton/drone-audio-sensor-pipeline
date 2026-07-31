"""Barrel Proof — the device-signing spine for the drone-audio pipeline.

Every request a sensor makes to the pipeline (enrollment, config, audio, SoH) is
an **ES256 compact JWS**: a P-256 signature the cloud verifies *before* it trusts
any field in the message. This module is the minimal, dependency-light reference
for producing those signatures. It is byte-for-byte compatible with the server's
verifier (`ingest/src/ingest/signing.py`) and the on-device Kotlin implementation
(`phone/.../identity/Es256Jws.kt`) — the same fixed test vectors pass against all
three.

JOSE conventions (do not deviate — the server rejects anything else):
  * algorithm is **ES256 only** (ECDSA, curve P-256 / secp256r1, SHA-256);
  * every segment is **base64url without padding**;
  * the ES256 signature is the fixed-width JOSE form ``r || s`` (64 bytes),
    NOT the ASN.1/DER form most crypto libraries emit — convert before encoding;
  * the signing input is ``ASCII(protected_b64) + "." + ASCII(payload_b64)``;
  * the key id is ``kid = base64url(SHA-256(SubjectPublicKeyInfo DER))``.

Only dependency: `cryptography` (pip install cryptography).
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)

_COORD_BYTES = 32  # P-256 field element width


# --- base64url (no padding) --------------------------------------------------

def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


# --- key material ------------------------------------------------------------

def generate_private_key() -> ec.EllipticCurvePrivateKey:
    """Create a fresh P-256 device key. In production keep the PRIVATE key in
    hardware (Android Keystore / a TPM / an HSM) and never let it leave; this
    helper is for software sensors and testing."""
    return ec.generate_private_key(ec.SECP256R1())


def save_private_key(key: ec.EllipticCurvePrivateKey, path: str) -> None:
    with open(path, "wb") as fh:
        fh.write(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ))


def load_private_key(path: str) -> ec.EllipticCurvePrivateKey:
    with open(path, "rb") as fh:
        return serialization.load_pem_private_key(fh.read(), password=None)


# --- identity: kid + JWK -----------------------------------------------------

def kid_for_public_key(public_key: ec.EllipticCurvePublicKey) -> str:
    """The device's stable id: base64url(SHA-256(SPKI DER)). Same key -> same kid,
    forever; the cloud binds this kid to your assigned device id at enrollment."""
    spki = public_key.public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return b64url_encode(hashlib.sha256(spki).digest())


def public_key_to_jwk(public_key: ec.EllipticCurvePublicKey) -> dict:
    """The public key as an RFC 7518 EC JWK. Sent in enrollment so the server can
    reconstruct the key and pin the kid."""
    nums = public_key.public_numbers()
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": b64url_encode(nums.x.to_bytes(_COORD_BYTES, "big")),
        "y": b64url_encode(nums.y.to_bytes(_COORD_BYTES, "big")),
    }


def jwk_to_public_key(jwk: dict) -> ec.EllipticCurvePublicKey:
    """Rebuild a public key from an EC/P-256 JWK — used to verify the cloud's
    Azure-signed responses against the public key you pin during onboarding."""
    if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise ValueError("only EC/P-256 JWKs are supported")
    x = int.from_bytes(b64url_decode(jwk["x"]), "big")
    y = int.from_bytes(b64url_decode(jwk["y"]), "big")
    return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()


# --- ES256 compact JWS -------------------------------------------------------

def _der_to_jose(der: bytes) -> bytes:
    r, s = decode_dss_signature(der)
    return r.to_bytes(_COORD_BYTES, "big") + s.to_bytes(_COORD_BYTES, "big")


def _jose_to_der(sig: bytes) -> bytes:
    if len(sig) != 2 * _COORD_BYTES:
        raise ValueError(f"ES256 signature must be {2 * _COORD_BYTES} bytes, got {len(sig)}")
    r = int.from_bytes(sig[:_COORD_BYTES], "big")
    s = int.from_bytes(sig[_COORD_BYTES:], "big")
    return encode_dss_signature(r, s)


def _canonical(obj: dict[str, Any]) -> bytes:
    # Compact + sorted so a re-serialization signs identical bytes.
    return json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")


def sign_compact(private_key: ec.EllipticCurvePrivateKey, header: dict, payload: dict) -> str:
    """Produce a compact ES256 JWS: ``<protected>.<payload>.<signature>``.

    `header` must set ``alg="ES256"`` and ``kid`` = this key's kid. `payload` is a
    JSON object (the enrollment request, burst manifest, SoH envelope, ...). The
    signature is over ``protected_b64 + "." + payload_b64``.
    """
    protected_b64 = b64url_encode(_canonical(header))
    payload_b64 = b64url_encode(_canonical(payload))
    signing_input = (protected_b64 + "." + payload_b64).encode("ascii")
    der = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    sig_b64 = b64url_encode(_der_to_jose(der))
    return f"{protected_b64}.{payload_b64}.{sig_b64}"


def verify_compact(jws: str, public_key: ec.EllipticCurvePublicKey) -> dict:
    """Verify an ES256 compact JWS and return its payload dict. Use this to check
    the cloud's Azure-signed responses against the pinned Azure public key. Raises
    on any failure (bad alg, tampered payload, wrong key)."""
    from cryptography.exceptions import InvalidSignature

    protected_b64, payload_b64, sig_b64 = jws.split(".")
    header = json.loads(b64url_decode(protected_b64))
    if header.get("alg") != "ES256":
        raise ValueError(f"unexpected alg {header.get('alg')!r}")
    signing_input = (protected_b64 + "." + payload_b64).encode("ascii")
    try:
        public_key.verify(_jose_to_der(b64url_decode(sig_b64)), signing_input,
                          ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise ValueError("signature does not verify") from exc
    return json.loads(b64url_decode(payload_b64))


def sha256_b64url(data: bytes) -> str:
    """base64url(SHA-256(data)) — the exact form the pipeline expects for the
    ``audio_sha256`` field that binds a burst's metadata to its raw audio body."""
    return b64url_encode(hashlib.sha256(data).digest())
