"""Wire the device-signing dependencies from config (deployment glue).

Builds the Cosmos-backed registry -> hot-path resolver, and the enrollment
service, from [Config]. Kept out of app.py/main.py so the construction is
importable and the "not configured" paths are unit-testable; the live azure
clients are built lazily (SDK imported only when an endpoint is configured).

Passwordless: the Cosmos client uses DefaultAzureCredential (the same managed
identity the rest of the fleet uses). The Azure config-signing key is loaded from
a PEM for R&D; production should source it from Key Vault.
"""

from __future__ import annotations

import logging

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .config import Config
from .cosmos_registry import CosmosDeviceRegistry
from .enrollment import ChallengeStore, EnrollmentService
from .registry import CachedKeyResolver

log = logging.getLogger("ingest.deps")


def load_signing_key(pem: str) -> ec.EllipticCurvePrivateKey | None:
    if not pem.strip():
        return None
    key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError("AZURE_SIGNING_KEY_PEM is not an EC private key")
    return key


def build_registry(cfg: Config) -> CosmosDeviceRegistry | None:
    """Build the Cosmos registry, or None if no endpoint is configured.

    Containers are created if absent (slot/OTP docs partition on /device_id, key
    docs on /kid) so a fresh deployment is self-provisioning.
    """
    if not cfg.cosmos_endpoint:
        return None
    from azure.cosmos import CosmosClient, PartitionKey  # lazy: SDK optional
    from azure.identity import DefaultAzureCredential

    client = CosmosClient(cfg.cosmos_endpoint, credential=DefaultAzureCredential())
    db = client.create_database_if_not_exists(cfg.cosmos_database)
    slots = db.create_container_if_not_exists(
        cfg.cosmos_slots_container, PartitionKey(path="/device_id"))
    keys = db.create_container_if_not_exists(
        cfg.cosmos_keys_container, PartitionKey(path="/kid"))
    log.info("cosmos registry: db=%s slots=%s keys=%s",
             cfg.cosmos_database, cfg.cosmos_slots_container, cfg.cosmos_keys_container)
    return CosmosDeviceRegistry.from_clients(slots, keys)


def build_resolver(cfg: Config, registry) -> CachedKeyResolver | None:
    if registry is None or not cfg.verify_signature:
        return None
    return CachedKeyResolver(registry, ttl_s=cfg.key_cache_ttl_s)


def build_enrollment(cfg: Config, registry) -> EnrollmentService | None:
    if registry is None or not cfg.enrollment_enabled:
        return None
    signing_key = load_signing_key(cfg.azure_signing_key_pem)
    if signing_key is None:
        log.error("ENROLLMENT_ENABLED but no AZURE_SIGNING_KEY_PEM — enrollment OFF")
        return None
    return EnrollmentService(
        registry=registry,
        challenges=ChallengeStore(ttl_s=cfg.challenge_ttl_s),
        azure_signing_key=signing_key,
        config_version=cfg.config_version,
    )


def build_all(cfg: Config):
    """Returns (resolver, enrollment) — either may be None when not configured."""
    registry = build_registry(cfg)
    return build_resolver(cfg, registry), build_enrollment(cfg, registry)
