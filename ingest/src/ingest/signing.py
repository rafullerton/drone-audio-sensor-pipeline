"""Device signature verification (ES256 compact JWS).

The crypto spine of the transport-neutral phone-identity design
(`docs/DEVICE_SIGNING_ARCHITECTURE_PLAN.local.md`). Phones sign each burst
manifest (and SoH report) with a P-256 key held in Android Keystore and present
it as a compact JWS in the `X-Device-JWS` header; Azure verifies the signature
*before* trusting any metadata.

This module is deliberately dependency-light (only `cryptography`) and has no
Redis/FastAPI coupling so it is unit-testable in isolation and shares fixed test
vectors with the Kotlin `Es256Jws` implementation
(`phone/.../identity/Es256Jws.kt`).

JOSE conventions used here:
  * base64url **without padding** for every encoded segment;
  * the ES256 signature is the JOSE fixed-width form `r || s` (64 bytes for
    P-256), NOT the ASN.1/DER form a JCA `Signature` emits — `_jose_to_der`
    bridges the two;
  * the signing input is ``ASCII(protected_b64) + "." + ASCII(payload_b64)``;
  * ``kid = base64url(SHA-256(SubjectPublicKeyInfo DER))``.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)

# P-256 only. The plan permits ES256 exclusively; reject everything else.
ALLOWED_ALGS = frozenset({"ES256"})
_COORD_BYTES = 32  # P-256 field element width


class SignatureError(Exception):
    """Base for any verification failure (bad alg, malformed, bad signature)."""


class UnsupportedAlgError(SignatureError):
    pass


class MalformedJwsError(SignatureError):
    pass


class BadSignatureError(SignatureError):
    pass


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    # Re-pad to a multiple of 4 before decoding (we strip padding on encode).
    pad = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(text + pad)
    except (ValueError, TypeError) as exc:
        raise MalformedJwsError(f"bad base64url segment: {exc}") from exc


def kid_for_spki(spki_der: bytes) -> str:
    """`kid` = base64url(SHA-256(SubjectPublicKeyInfo DER))."""
    return b64url_encode(hashlib.sha256(spki_der).digest())


def kid_for_public_key(public_key: ec.EllipticCurvePublicKey) -> str:
    spki = public_key.public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return kid_for_spki(spki)


def public_key_to_jwk(public_key: ec.EllipticCurvePublicKey) -> dict:
    nums = public_key.public_numbers()
    return {
        "kty": "EC",
        "crv": "P-256",
        "x": b64url_encode(nums.x.to_bytes(_COORD_BYTES, "big")),
        "y": b64url_encode(nums.y.to_bytes(_COORD_BYTES, "big")),
    }


def jwk_to_public_key(jwk: dict) -> ec.EllipticCurvePublicKey:
    if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise SignatureError("only EC/P-256 JWKs are supported")
    x = int.from_bytes(b64url_decode(jwk["x"]), "big")
    y = int.from_bytes(b64url_decode(jwk["y"]), "big")
    return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()


def _jose_to_der(sig: bytes) -> bytes:
    """Convert a fixed-width JOSE ECDSA signature (r||s) to ASN.1 DER."""
    if len(sig) != 2 * _COORD_BYTES:
        raise MalformedJwsError(
            f"ES256 signature must be {2 * _COORD_BYTES} bytes, got {len(sig)}"
        )
    r = int.from_bytes(sig[:_COORD_BYTES], "big")
    s = int.from_bytes(sig[_COORD_BYTES:], "big")
    return encode_dss_signature(r, s)


def _der_to_jose(der: bytes) -> bytes:
    """Convert an ASN.1/DER ECDSA signature to fixed-width JOSE r||s.

    Used to build test vectors; the device side does the same conversion in
    Kotlin so a JCA-emitted DER signature becomes a valid JOSE signature.
    """
    r, s = decode_dss_signature(der)
    return r.to_bytes(_COORD_BYTES, "big") + s.to_bytes(_COORD_BYTES, "big")


@dataclass(frozen=True)
class VerifiedJws:
    header: dict
    payload: bytes

    def payload_json(self) -> dict:
        return json.loads(self.payload)


class DeviceSignatureVerifier:
    """Verifies ES256 compact JWS produced by the phone.

    Stateless: callers resolve the public key for the JWS header `kid` from the
    device registry (with the in-memory cache described in the plan) and pass it
    in. This class only does the cryptography.
    """

    def __init__(self, allowed_algs: frozenset[str] = ALLOWED_ALGS) -> None:
        self._allowed_algs = allowed_algs

    @staticmethod
    def parse_header(jws: str) -> dict:
        """Decode the protected header WITHOUT verifying — used to read `kid`
        so the caller can look up the key before paying for a verify."""
        parts = jws.split(".")
        if len(parts) != 3:
            raise MalformedJwsError("compact JWS must have 3 dot-separated parts")
        try:
            return json.loads(b64url_decode(parts[0]))
        except (ValueError, UnicodeDecodeError) as exc:
            raise MalformedJwsError(f"bad protected header: {exc}") from exc

    def verify_compact(
        self, jws: str, public_key: ec.EllipticCurvePublicKey
    ) -> VerifiedJws:
        parts = jws.split(".")
        if len(parts) != 3:
            raise MalformedJwsError("compact JWS must have 3 dot-separated parts")
        protected_b64, payload_b64, sig_b64 = parts

        header = json.loads(b64url_decode(protected_b64))
        alg = header.get("alg")
        if alg not in self._allowed_algs:
            raise UnsupportedAlgError(f"alg {alg!r} not permitted")

        signing_input = (protected_b64 + "." + payload_b64).encode("ascii")
        der = _jose_to_der(b64url_decode(sig_b64))
        try:
            public_key.verify(der, signing_input, ec.ECDSA(hashes.SHA256()))
        except InvalidSignature as exc:
            raise BadSignatureError("signature does not verify") from exc

        return VerifiedJws(header=header, payload=b64url_decode(payload_b64))


def sign_compact(
    private_key: ec.EllipticCurvePrivateKey, header: dict, payload: bytes
) -> str:
    """Produce a compact ES256 JWS. Test/tooling helper (the device signs in
    Kotlin); kept here so vectors are generated by the same code that verifies."""
    protected_b64 = b64url_encode(
        json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    payload_b64 = b64url_encode(payload)
    signing_input = (protected_b64 + "." + payload_b64).encode("ascii")
    der = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    sig_b64 = b64url_encode(_der_to_jose(der))
    return f"{protected_b64}.{payload_b64}.{sig_b64}"
