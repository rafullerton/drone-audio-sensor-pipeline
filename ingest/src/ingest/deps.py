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
    from azure.cosmos import CosmosClient  # lazy: SDK optional
    from azure.identity import DefaultAzureCredential

    cred = (DefaultAzureCredential(managed_identity_client_id=cfg.managed_identity_client_id)
            if cfg.managed_identity_client_id else DefaultAzureCredential())
    client = CosmosClient(cfg.cosmos_endpoint, credential=cred)
    # Use plain client handles (no create_*): the managed identity holds DATA-plane
    # Cosmos rights, not control-plane, so it must NOT try to create the database /
    # containers at startup (that would 403 and crash). The two containers are
    # pre-created out-of-band (device_slots /device_id, device_keys /kid); a missing
    # container simply reads as "unknown kid" in shadow mode.
    db = client.get_database_client(cfg.cosmos_database)
    slots = db.get_container_client(cfg.cosmos_slots_container)
    keys = db.get_container_client(cfg.cosmos_keys_container)
    log.info("cosmos registry: db=%s slots=%s keys=%s",
             cfg.cosmos_database, cfg.cosmos_slots_container, cfg.cosmos_keys_container)
    return CosmosDeviceRegistry.from_clients(slots, keys)


def build_resolver(cfg: Config, registry) -> CachedKeyResolver | None:
    if registry is None or not cfg.verify_signature:
        return None
    return CachedKeyResolver(registry, ttl_s=cfg.key_cache_ttl_s)


def build_config_provider(cfg: Config):
    """A callable device_id -> operational config dict, read from the Cosmos
    `device_config` container (PK /device_id). Missing doc / no container / any
    error => {} (the service then applies safe defaults: capture on). DATA-plane
    only (no create); the container is pre-created out-of-band by the admin."""
    if not cfg.cosmos_endpoint:
        return None
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential

    cred = (DefaultAzureCredential(managed_identity_client_id=cfg.managed_identity_client_id)
            if cfg.managed_identity_client_id else DefaultAzureCredential())
    client = CosmosClient(cfg.cosmos_endpoint, credential=cred)
    container = (client.get_database_client(cfg.cosmos_database)
                 .get_container_client(cfg.cosmos_config_container))

    def provider(device_id: str) -> dict:
        try:
            doc = container.read_item(item=device_id, partition_key=device_id)
        except Exception:  # noqa: BLE001 — missing doc/container => defaults
            return {}
        return {k: doc[k] for k in ("capture_enabled", "soh_interval_s", "config_version",
                                    "kiosk_enabled", "capture_mode", "ganon", "ota", "command") if k in doc}

    return provider


def build_soh_history(cfg: Config):
    """Cosmos-backed SoH history writer (one doc per verified /v1/soh heartbeat),
    or None when Cosmos / the container name isn't configured. DATA-plane only
    (no create); the `soh_history` container is TF-provisioned (90-day TTL)."""
    if not cfg.cosmos_endpoint or not cfg.cosmos_soh_history_container:
        return None
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential

    from .soh_history import SohHistoryWriter
    cred = (DefaultAzureCredential(managed_identity_client_id=cfg.managed_identity_client_id)
            if cfg.managed_identity_client_id else DefaultAzureCredential())
    client = CosmosClient(cfg.cosmos_endpoint, credential=cred)
    container = (client.get_database_client(cfg.cosmos_database)
                 .get_container_client(cfg.cosmos_soh_history_container))
    log.info("soh history -> %s/%s", cfg.cosmos_database, cfg.cosmos_soh_history_container)
    return SohHistoryWriter(container)


def build_pending_store(cfg: Config):
    """Cosmos-backed pending-enrollment queue for the admin accept-phones page,
    or None if Cosmos isn't configured."""
    if not cfg.cosmos_endpoint:
        return None
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential

    from .pending_store import CosmosPendingStore
    cred = (DefaultAzureCredential(managed_identity_client_id=cfg.managed_identity_client_id)
            if cfg.managed_identity_client_id else DefaultAzureCredential())
    client = CosmosClient(cfg.cosmos_endpoint, credential=cred)
    container = (client.get_database_client(cfg.cosmos_database)
                 .get_container_client(cfg.cosmos_pending_container))
    return CosmosPendingStore(container)


def build_enrollment(cfg: Config, registry, config_provider=None, pending_store=None) -> EnrollmentService | None:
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
        key_ttl_s=cfg.key_ttl_s,
        config_provider=config_provider,
        pending_store=pending_store,
    )


def build_detections_container(cfg: Config):
    """Cosmos `detections` container proxy for the edge-detection mirror, or None
    when Cosmos isn't configured. DATA-plane only (no create) — this is the SAME
    container the validator writes; edge detections just upsert into it."""
    if not cfg.cosmos_endpoint or not cfg.cosmos_detections_container:
        return None
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential
    cred = (DefaultAzureCredential(managed_identity_client_id=cfg.managed_identity_client_id)
            if cfg.managed_identity_client_id else DefaultAzureCredential())
    client = CosmosClient(cfg.cosmos_endpoint, credential=cred)
    container = (client.get_database_client(cfg.cosmos_database)
                 .get_container_client(cfg.cosmos_detections_container))
    log.info("edge detections -> %s/%s", cfg.cosmos_database, cfg.cosmos_detections_container)
    return container


def build_mag_anomalies_container(cfg: Config):
    """Cosmos `mag_anomalies` container proxy for magnetometer anomaly events, or
    None when Cosmos / the container name / the feature isn't configured — in
    which case detection is simply off and frames still store normally.
    DATA-plane only (no create); the container is provisioned out of band."""
    if not cfg.mag_anomaly_enabled:
        return None
    if not cfg.cosmos_endpoint or not cfg.cosmos_mag_anomalies_container:
        return None
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential
    cred = (DefaultAzureCredential(managed_identity_client_id=cfg.managed_identity_client_id)
            if cfg.managed_identity_client_id else DefaultAzureCredential())
    client = CosmosClient(cfg.cosmos_endpoint, credential=cred)
    container = (client.get_database_client(cfg.cosmos_database)
                 .get_container_client(cfg.cosmos_mag_anomalies_container))
    log.info("mag anomalies -> %s/%s", cfg.cosmos_database, cfg.cosmos_mag_anomalies_container)
    return container


def build_all(cfg: Config):
    """Returns (resolver, enrollment, soh_history, detections_container,
    mag_anomalies_container) — each may be None when not configured."""
    registry = build_registry(cfg)
    provider = build_config_provider(cfg) if cfg.enrollment_enabled else None
    pending = build_pending_store(cfg) if cfg.enrollment_enabled else None
    return (build_resolver(cfg, registry),
            build_enrollment(cfg, registry, provider, pending),
            build_soh_history(cfg),
            build_detections_container(cfg),
            build_mag_anomalies_container(cfg))
