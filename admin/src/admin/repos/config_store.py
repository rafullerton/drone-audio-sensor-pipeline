"""Per-device operational config store (Cosmos `device_config`, PK /device_id).

The IoT-twin-`desired` replacement: the admin writes `capture_enabled` here; the
phone reads it Azure-signed via ingest `/v1/device-config`. Best-effort — wired
alongside the IoT path during the cutover.
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("admin.config_store")


class DeviceConfigRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._container = None

    async def connect(self) -> None:
        if not self._cfg.cosmos_endpoint:
            return
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.cosmos_config_container)
        log.info("device config store -> %s/%s", self._cfg.cosmos_database,
                 self._cfg.cosmos_config_container)

    async def set_capture(self, device_id: str, enabled: bool, by: str = "") -> int | None:
        """Set capture_enabled, bumping config_version (monotonic, anti-rollback)."""
        if self._container is None:
            return None
        try:
            doc = await self._container.read_item(device_id, partition_key=device_id)
        except Exception:  # noqa: BLE001 — first write / missing doc
            doc = {"id": device_id, "device_id": device_id, "config_version": 0}
        doc["capture_enabled"] = bool(enabled)
        doc["config_version"] = int(doc.get("config_version", 0)) + 1
        doc["updated_ms"] = int(time.time() * 1000)
        doc["updated_by"] = by
        await self._container.upsert_item(doc)
        return doc["config_version"]

    async def set_capture_mode(self, device_id: str, mode: str, by: str = "") -> int | None:
        """Set capture_mode ('raw' = Data / stream, 'edge' = on-device detection, or
        'both'), bumping config_version. The phone reads it Azure-signed via
        /v1/device-config (same channel as capture_enabled). Only the unified
        (Gen 4.x) build acts on it — inert on the current Gen 3.x fleet."""
        if self._container is None:
            return None
        try:
            doc = await self._container.read_item(device_id, partition_key=device_id)
        except Exception:  # noqa: BLE001 — first write / missing doc
            doc = {"id": device_id, "device_id": device_id, "config_version": 0}
        doc["capture_mode"] = mode
        doc["config_version"] = int(doc.get("config_version", 0)) + 1
        doc["updated_ms"] = int(time.time() * 1000)
        doc["updated_by"] = by
        await self._container.upsert_item(doc)
        return doc["config_version"]

    async def get_capture_mode(self, device_id: str) -> str | None:
        """The desired capture_mode set in device_config (None if unset/unavailable)."""
        if self._container is None:
            return None
        try:
            doc = await self._container.read_item(device_id, partition_key=device_id)
            return doc.get("capture_mode")
        except Exception:  # noqa: BLE001
            return None

    async def set_ganon_config(self, device_id: str, detection_config: str,
                               template_bank: str = "", by: str = "") -> int | None:
        """Config-only GANON push — mirrors scripts/ganon_push.py's
        write_device_config_ganon (the CONFIG-ONLY shape, no new .npz upload): set
        ``device_config[dev].ganon = {config_version, detection_config, template_bank?}``
        and bump the doc config_version. The phone's ConfigPoller applies it and the
        edge detector reloads (baked-in fallback on failure). The ganon config_version
        is auto-incremented from the last pushed value so it always increases (the
        phone acts only on an increase). Returns the new ganon config_version.

        Uploading a NEW template bank (.npz) still goes through the CLI script — that
        needs a per-device blob + SAS. Here ``template_bank`` names an ALREADY-BAKED
        bank (or is left blank to keep the phone's current one)."""
        if self._container is None:
            return None
        try:
            doc = await self._container.read_item(device_id, partition_key=device_id)
        except Exception:  # noqa: BLE001 — first write / missing doc
            doc = {"id": device_id, "device_id": device_id, "config_version": 0}
        prev = int((doc.get("ganon") or {}).get("config_version") or 0)
        gver = prev + 1
        ganon = {"config_version": gver, "detection_config": detection_config}
        if template_bank:
            ganon["template_bank"] = template_bank
        doc["ganon"] = ganon
        doc["config_version"] = int(doc.get("config_version", 0)) + 1
        doc["updated_ms"] = int(time.time() * 1000)
        doc["updated_by"] = by
        await self._container.upsert_item(doc)
        return gver

    async def get_ganon(self, device_id: str) -> dict | None:
        """The desired GANON descriptor set in device_config (None if unset)."""
        if self._container is None:
            return None
        try:
            doc = await self._container.read_item(device_id, partition_key=device_id)
            return doc.get("ganon")
        except Exception:  # noqa: BLE001
            return None

    async def set_command(self, device_id: str, action: str, by: str = "") -> str | None:
        """Queue a remote command (wipe/reboot/active/inactive) the phone reads via
        signed /v1/device-config — the C2D replacement. The id makes it run once."""
        if self._container is None:
            return None
        import secrets
        cmd_id = f"{action}-{int(time.time())}-{secrets.token_hex(3)}"
        try:
            doc = await self._container.read_item(device_id, partition_key=device_id)
        except Exception:  # noqa: BLE001
            doc = {"id": device_id, "device_id": device_id, "config_version": 0}
        doc["command"] = {"id": cmd_id, "action": action}
        doc["config_version"] = int(doc.get("config_version", 0)) + 1
        doc["updated_ms"] = int(time.time() * 1000)
        doc["updated_by"] = by
        await self._container.upsert_item(doc)
        return cmd_id

    async def set_ota(self, device_id: str, version_code: int, url: str,
                      sha256: str, by: str = "") -> int | None:
        """Set the OTA descriptor the phone reads via signed /v1/device-config —
        the IoT-twin-OTA replacement. The phone version-gates + sha256-verifies."""
        if self._container is None:
            return None
        try:
            doc = await self._container.read_item(device_id, partition_key=device_id)
        except Exception:  # noqa: BLE001
            doc = {"id": device_id, "device_id": device_id, "config_version": 0}
        doc["ota"] = {"version_code": int(version_code), "url": url, "sha256": sha256}
        doc["config_version"] = int(doc.get("config_version", 0)) + 1
        doc["updated_ms"] = int(time.time() * 1000)
        doc["updated_by"] = by
        await self._container.upsert_item(doc)
        return doc["config_version"]

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if getattr(self, "_credential", None) is not None:
            await self._credential.close()
