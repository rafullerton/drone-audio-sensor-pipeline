"""Device repositories: registry + live state + lifecycle commands.

  * LocalDeviceRepo — derives a device list from recent detections (dev/local;
    no IoT Hub needed). "last seen" = last detection time; commands are logged.
  * IoTHubDeviceRepo — queries IoT Hub device twins for the registry + reported
    state/SoH, and invokes direct methods / twin desired for lifecycle actions
    (prod). Azure IoT service SDK imported lazily.

A device dict carries: device_id, site, lat, lon, state, origin, app_version,
last_seen_ms, online ("online"|"stale"|"offline").

NOTE: the IoT Hub path targets azure-iot-hub 2.x; verify twin/method signatures
on first real run (not exercised in this environment).
"""

from __future__ import annotations

import json
import logging

from ..site import normalize_site
import time

log = logging.getLogger("admin.devices")


def _online(last_seen_ms: int, warn_s: int, off_s: int) -> str:
    if not last_seen_ms:
        return "offline"
    age = (time.time() * 1000 - last_seen_ms) / 1000
    if age <= warn_s:
        return "online"
    if age <= off_s:
        return "stale"
    return "offline"


class LocalDeviceRepo:
    source = "local"
    can_command = False

    def __init__(self, cfg, detection_repo) -> None:
        self._cfg = cfg
        self._detections = detection_repo

    async def connect(self) -> None:
        log.info("devices derived from recent detections (local mode)")

    async def list_devices(self) -> list[dict]:
        detections = await self._detections.recent()
        by_device: dict[str, dict] = {}
        for d in detections:
            dev = d.get("device_id")
            if not dev:
                continue
            ts = int(d.get("confirmed_ms") or d.get("captured_ms") or 0)
            cur = by_device.get(dev)
            if cur is None or ts > cur["last_seen_ms"]:
                by_device[dev] = {
                    "device_id": dev,
                    "site": normalize_site(d.get("site", ""), dev, d.get("origin", "device")),
                    "lat": d.get("lat"),
                    "lon": d.get("lon"),
                    "state": "active",
                    "origin": "device",
                    "app_version": "",
                    "last_seen_ms": ts,
                    "last_detection_ms": ts,
                }
        devices = list(by_device.values())
        for dev in devices:
            dev["online"] = _online(
                dev["last_seen_ms"], self._cfg.stale_warning_seconds, self._cfg.stale_offline_seconds
            )
        return sorted(devices, key=lambda d: d["device_id"])

    async def set_state(self, device_id: str, state: str) -> bool:
        log.info("[local] would set %s -> state=%s (IoT Hub disabled)", device_id, state)
        return True

    async def send_command(self, device_id: str, command: str) -> bool:
        log.info("[local] would invoke %s on %s (IoT Hub disabled)", command, device_id)
        return True

    async def close(self) -> None:
        pass


class IoTHubDeviceRepo:
    source = "iothub"
    can_command = True

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._registry = None

    async def connect(self) -> None:
        from azure.iot.hub import IoTHubRegistryManager

        cs = (self._cfg.iothub_connection_string or "").strip()
        # Diagnostic: log only the SHAPE of the secret, never the key. An empty
        # value here means the IOTHUB_CONNECTION_STRING secretRef did not bind
        # to this revision (a Container Apps quirk when a secret is added after
        # the revision spec) — surfaces as a clear error instead of an opaque
        # "dictionary update sequence element #0 has length 1" SDK parse crash.
        host = ""
        for seg in cs.split(";"):
            if seg.startswith("HostName="):
                host = seg.split("=", 1)[1]
        log.info("iothub connection string: len=%d host=%r", len(cs), host)
        if not cs or "HostName=" not in cs:
            raise RuntimeError(
                f"IOTHUB_CONNECTION_STRING is empty or malformed (len={len(cs)}); "
                "the secret did not resolve into this revision"
            )
        self._registry = IoTHubRegistryManager.from_connection_string(cs)
        log.info("devices from IoT Hub registry")

    async def list_devices(self) -> list[dict]:
        import asyncio

        # azure-iot-hub is synchronous; run the twin query off the loop.
        def _query() -> list[dict]:
            twins = self._registry.query_iot_hub(
                {"query": "SELECT * FROM devices"}
            ).items or []
            out: list[dict] = []
            for t in twins:
                reported = (getattr(t, "properties", None).reported
                            if getattr(t, "properties", None) else {}) or {}
                tags = getattr(t, "tags", {}) or {}
                loc = reported.get("location", {}) or {}
                last = _iso_to_ms(getattr(t, "last_activity_time", None))
                # connectionState is the live MQTT/AMQP link — the truest "is it
                # streaming" signal. A connected device is online regardless of
                # how recently it sent a D2C message (lastActivityTime can lag).
                conn = (getattr(t, "connection_state", "") or "").lower()
                online = "online" if conn == "connected" else _online(
                    last, self._cfg.stale_warning_seconds, self._cfg.stale_offline_seconds
                )
                # SoH from twin reported props (phones report it; Argos reports
                # sohAvailable=false / nulls). batteryPercent < 0 or missing = N/A.
                bp = reported.get("batteryPercent")
                temp_dc = reported.get("batteryTemperatureDeciC")
                # Display under the data-plane codeword so this row (with its SoH)
                # matches the codeword-keyed Sensors/detections views.
                dev_id = self._cfg.device_alias.get(t.device_id, t.device_id)
                out.append({
                    "device_id": dev_id,
                    "site": normalize_site(reported.get("site", ""), dev_id, tags.get("origin", "")),
                    "lat": loc.get("lat"),
                    "lon": loc.get("lon"),
                    "altitude": loc.get("altitude"),
                    "state": reported.get("state", "active"),
                    "origin": tags.get("origin", ""),
                    "app_version": reported.get("appVersion", ""),
                    "device_type": reported.get("deviceType", ""),
                    "last_seen_ms": last,
                    "last_detection_ms": 0,
                    "online": online,
                    # SoH (None => unavailable / not reported)
                    "battery_percent": bp if isinstance(bp, (int, float)) and bp >= 0 else None,
                    "battery_temp_c": (temp_dc / 10.0) if isinstance(temp_dc, (int, float)) else None,
                    "charging": reported.get("charging"),
                    "cell_rssi_dbm": reported.get("cellularRssiDbm"),
                    "wifi_rssi_dbm": reported.get("wifiRssiDbm"),
                    "network_type": (reported.get("networkType") or "").lower(),
                    "soh_reported_ms": reported.get("sohReportedAtMs"),
                })
            return sorted(out, key=lambda d: d["device_id"])

        return await asyncio.to_thread(_query)

    async def set_state(self, device_id: str, state: str) -> bool:
        import asyncio

        # The UI shows the codeword; IoT Hub knows the real identity. Map back.
        iot_id = self._cfg.device_alias_reverse.get(device_id, device_id)

        def _update() -> None:
            twin = self._registry.get_twin(iot_id)
            self._registry.update_twin(iot_id, _desired_state_patch(state), twin.etag)

        await asyncio.to_thread(_update)
        return True

    async def send_command(self, device_id: str, command: str) -> bool:
        import asyncio

        from azure.iot.hub.models import CloudToDeviceMethod

        iot_id = self._cfg.device_alias_reverse.get(device_id, device_id)

        def _invoke() -> None:
            self._registry.invoke_device_method(
                iot_id, CloudToDeviceMethod(method_name=command, payload={})
            )

        await asyncio.to_thread(_invoke)
        return True

    async def close(self) -> None:
        self._registry = None


def _desired_state_patch(state: str):
    return {"properties": {"desired": {"state": state}}}


def _iso_to_ms(value) -> int:
    if not value:
        return 0
    from datetime import datetime
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return 0


class SigningRegistryDeviceRepo:
    """Registered tab from the SIGNING registry (Cosmos device_slots/device_keys)
    + signed SoH (Redis sensors:soh) — the IoT-Hub-registry replacement. Lists the
    enrolled signed fleet with key status + SoH; lifecycle is via the device_config
    store (server.py set_state), so command methods here are no-ops."""
    source = "registry"
    can_command = True  # via device_config writes, not IoT

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._slots = None
        self._keys = None
        self._redis = None

    async def connect(self) -> None:
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential
        import redis.asyncio as aioredis

        self._cred = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._cred)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._slots = db.get_container_client(self._cfg.cosmos_slots_container)
        self._keys = db.get_container_client(self._cfg.cosmos_keys_container)
        self._redis = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
        log.info("devices from signing registry (%s/%s)", self._cfg.cosmos_database,
                 self._cfg.cosmos_slots_container)

    async def list_devices(self) -> list[dict]:
        import time
        soh_raw = {}
        try:
            soh_raw = await self._redis.hgetall("sensors:soh")
        except Exception:  # noqa: BLE001
            pass
        out: list[dict] = []
        now = time.time()
        try:
            async for slot in self._slots.read_all_items():
                dev = slot.get("device_id") or slot.get("id")
                slot_type = slot.get("type")
                if not dev or (slot_type is not None and slot_type != "slot"):
                    continue
                kid = slot.get("active_kid")
                key = {}
                if kid:
                    try:
                        key = await self._keys.read_item(kid, partition_key=kid)
                    except Exception:  # noqa: BLE001
                        key = {}
                exp = key.get("expires_at")
                # Token-auth feeders (gov blob, auto-enrolled) have NO Barrel Proof
                # key — show "token", not a green "active", so they're not mistaken
                # for a validated signed phone.
                if not kid and (slot.get("auth") == "token"
                                or slot.get("origin") in ("gov", "argos")):
                    key_state = "token"
                else:
                    key_state = ("expired" if exp and exp < now else key.get("status", "active"))
                row = {
                    "device_id": dev,
                    "site": normalize_site("", dev, slot.get("origin", "device")),
                    "state": "active",
                    "app_version": "",
                    "device_type": "",
                    "key_state": key_state,
                    "key_expires_ms": int(exp) * 1000 if exp else None,
                    "key_enrolled_ms": int(key["enrolled_at"]) * 1000 if key.get("enrolled_at") else None,
                    "attestation_level": key.get("attestation_level", ""),
                }
                s = soh_raw.get(dev)
                if s:
                    try:
                        d = json.loads(s)
                        bp = d.get("batteryPercent")
                        tdc = d.get("batteryTemperatureDeciC")
                        row.update({
                            "battery_percent": bp if isinstance(bp, (int, float)) and bp >= 0 else None,
                            "battery_temp_c": (tdc / 10.0) if isinstance(tdc, (int, float)) else None,
                            "charging": d.get("charging"),
                            "cell_rssi_dbm": d.get("cellularRssiDbm"),
                            "wifi_rssi_dbm": d.get("wifiRssiDbm"),
                            "network_type": (d.get("networkType") or "").lower(),
                            "soh_reported_ms": d.get("sohReportedAtMs"),
                            "device_type": d.get("deviceType", ""),
                            "app_version": d.get("appVersion", ""),
                            "lat": d.get("latitude"), "lon": d.get("longitude"),
                        })
                        soh_at_ms = int(d.get("at", 0) * 1000)
                        row["last_seen_ms"] = soh_at_ms
                        row["online"] = _online(
                            soh_at_ms,
                            self._cfg.stale_warning_seconds,
                            self._cfg.stale_offline_seconds,
                        )
                    except (TypeError, ValueError):
                        pass
                row.setdefault("last_seen_ms", 0)
                row.setdefault("online", "offline")
                out.append(row)
        except Exception as exc:  # noqa: BLE001
            log.error("device registry read failed: %s", exc)
        return sorted(out, key=lambda d: d["device_id"])

    async def set_state(self, device_id: str, state: str) -> bool:
        return True  # lifecycle via device_config (server.py)

    async def send_command(self, device_id: str, command: str) -> bool:
        return True  # lifecycle via device_config (server.py)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if getattr(self, "_cred", None) is not None:
            await self._cred.close()
        if self._redis is not None:
            await self._redis.aclose()


def build_device_repo(cfg, detection_repo):
    if cfg.devices_source == "iothub":
        return IoTHubDeviceRepo(cfg)
    if cfg.devices_source == "registry":
        return SigningRegistryDeviceRepo(cfg)
    return LocalDeviceRepo(cfg, detection_repo)
