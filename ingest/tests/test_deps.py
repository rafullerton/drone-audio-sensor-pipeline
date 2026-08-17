"""Wiring tests for deps.build_* — the not-configured paths and key loading.

The live Cosmos path needs azure-cosmos + a real endpoint and is exercised
elsewhere; here we prove the disabled defaults stay inert and the signing-key
loader is correct (so a misconfigured deploy fails safe, not silently on).
"""

from __future__ import annotations

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from ingest.config import Config
from ingest.deps import build_all, build_enrollment, build_resolver, load_signing_key
from ingest.registry import CachedKeyResolver, InMemoryDeviceRegistry


def _ec_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def test_load_signing_key_empty_is_none():
    assert load_signing_key("") is None
    assert load_signing_key("   ") is None


def test_load_signing_key_ec_roundtrips():
    key = load_signing_key(_ec_pem())
    assert isinstance(key, ec.EllipticCurvePrivateKey)


def test_load_signing_key_rejects_non_ec():
    rsa_pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    with pytest.raises(ValueError):
        load_signing_key(rsa_pem)


def test_default_config_is_inert():
    cfg = Config()
    resolver, enrollment, soh_history, detections, mag_anomalies = build_all(cfg)
    # nothing configured => inert (incl. the edge-detection Cosmos mirror and the
    # magnetometer anomaly writer — no Cosmos endpoint means no detection, and
    # frames still store to blob exactly as before)
    assert resolver is None and enrollment is None
    assert soh_history is None and detections is None and mag_anomalies is None


def test_resolver_requires_verify_flag():
    reg = InMemoryDeviceRegistry()
    cfg = Config()
    cfg.verify_signature = False
    assert build_resolver(cfg, reg) is None
    cfg.verify_signature = True
    assert isinstance(build_resolver(cfg, reg), CachedKeyResolver)


def test_enrollment_requires_key():
    reg = InMemoryDeviceRegistry()
    cfg = Config()
    cfg.enrollment_enabled = True
    cfg.azure_signing_key_pem = ""        # enabled but no key -> fail safe (None)
    assert build_enrollment(cfg, reg) is None
    cfg.azure_signing_key_pem = _ec_pem()
    assert build_enrollment(cfg, reg) is not None


def test_enrollment_disabled_by_default():
    reg = InMemoryDeviceRegistry()
    assert build_enrollment(Config(), reg) is None
