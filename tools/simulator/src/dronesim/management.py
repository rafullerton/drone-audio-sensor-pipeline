"""Management plane — Azure IoT Hub device clients.

Each simulated device is an IoT Hub device identity. This module carries
*management only* — state-of-health telemetry up, cloud-to-device commands
down. It never carries audio (that's the Redis data plane).

Two implementations behind a common interface:

  * :class:`IoTHubManagement` — real ``azure-iot-device`` client. Connection
    string per device (Gov or commercial; the host is embedded in the string,
    so no cloud-specific config is needed here).
  * :class:`LocalManagement` — no Azure dependency; logs telemetry and never
    receives commands. Lets the data plane run before a hub is provisioned.

Commands are normalized to a small set the device loop understands:
``wipe``, ``set_state``, ``reboot``. A handler callback receives
``(command, payload)``.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Awaitable, Callable, Protocol

log = logging.getLogger("dronesim.management")

CommandHandler = Callable[[str, dict], Awaitable[None]]


class Management(Protocol):
    async def connect(self) -> None: ...
    async def send_telemetry(self, soh: dict) -> None: ...
    async def report_twin(self, props: dict) -> None: ...
    async def close(self) -> None: ...


class LocalManagement:
    """Stand-in used when ``SIM_MGMT_MODE=local``. No network."""

    def __init__(self, device_id: str, on_command: CommandHandler | None = None) -> None:
        self._device_id = device_id

    async def connect(self) -> None:
        log.info("[%s] management: local mode (no IoT Hub)", self._device_id)

    async def send_telemetry(self, soh: dict) -> None:
        log.debug("[%s] telemetry %s", self._device_id, json.dumps(soh))

    async def report_twin(self, props: dict) -> None:
        log.debug("[%s] twin %s", self._device_id, json.dumps(props))

    async def close(self) -> None:
        pass


class IoTHubManagement:
    """Real IoT Hub device client (lazy import of azure-iot-device)."""

    def __init__(self, device_id: str, conn_str: str, on_command: CommandHandler | None = None) -> None:
        self._device_id = device_id
        self._conn_str = conn_str
        self._on_command = on_command
        self._client = None  # azure.iot.device.aio.IoTHubDeviceClient

    @classmethod
    def from_conn_dir(
        cls, device_id: str, conn_dir: str, on_command: CommandHandler | None = None
    ) -> "IoTHubManagement":
        path = os.path.join(conn_dir, f"{device_id}.conn")
        if not os.path.exists(path):
            raise FileNotFoundError(
                f"no connection string for {device_id} at {path}; run "
                f"scripts/provision_iothub.sh or set SIM_MGMT_MODE=local"
            )
        with open(path, "r", encoding="utf-8") as fh:
            conn = fh.read().strip()
        return cls(device_id, conn, on_command)

    async def connect(self) -> None:
        from azure.iot.device.aio import IoTHubDeviceClient

        self._client = IoTHubDeviceClient.create_from_connection_string(self._conn_str)
        self._client.on_message_received = self._handle_c2d
        self._client.on_method_request_received = self._handle_method
        await self._client.connect()
        log.info("[%s] management: connected to IoT Hub", self._device_id)

    async def send_telemetry(self, soh: dict) -> None:
        from azure.iot.device import Message

        msg = Message(json.dumps(soh))
        msg.content_type = "application/json"
        msg.content_encoding = "utf-8"
        msg.custom_properties["kind"] = "soh"
        await self._client.send_message(msg)

    async def report_twin(self, props: dict) -> None:
        await self._client.patch_twin_reported_properties(props)

    async def _dispatch(self, command: str, payload: dict) -> None:
        log.info("[%s] command received: %s %s", self._device_id, command, payload)
        if self._on_command:
            await self._on_command(command, payload)

    async def _handle_c2d(self, message) -> None:
        try:
            body = json.loads(message.data.decode("utf-8"))
        except (ValueError, AttributeError):
            body = {"raw": getattr(message, "data", None)}
        command = body.get("command") or message.custom_properties.get("command", "")
        await self._dispatch(command, body)

    async def _handle_method(self, request) -> None:
        from azure.iot.device import MethodResponse

        await self._dispatch(request.name, request.payload or {})
        resp = MethodResponse.create_from_method_request(request, 200, {"accepted": True})
        await self._client.send_method_response(resp)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.shutdown()
            self._client = None


def _conn_map_from_env(raw: str) -> dict:
    """Parse ``SIM_MGMT_CONN_JSON`` — a ``{device_id: connection_string}`` map.
    Lets a container receive all per-device IoT Hub connection strings as one
    secret env var instead of mounting a ``.conn`` file per device."""
    if not raw:
        return {}
    try:
        m = json.loads(raw)
    except ValueError:
        log.error("SIM_MGMT_CONN_JSON is not valid JSON; ignoring")
        return {}
    return {str(k): str(v) for k, v in m.items()} if isinstance(m, dict) else {}


def build_management(
    cfg, device_id: str, on_command: CommandHandler | None = None
) -> Management:
    if cfg.management.mode == "iothub":
        # Prefer an inline conn map (container secret) over on-disk .conn files.
        conn_map = _conn_map_from_env(cfg.management.conn_json)
        if device_id in conn_map:
            return IoTHubManagement(device_id, conn_map[device_id], on_command)
        return IoTHubManagement.from_conn_dir(device_id, cfg.management.conn_dir, on_command)
    return LocalManagement(device_id, on_command)
