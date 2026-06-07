"""IoT Hub management per feed (synchronous).

Each webcam feed is a real IoT Hub device (registered by the register script
with ``origin=webcam``). The bridge sends SoH telemetry and honors C2D commands.
``local`` mode logs only, so the data path can be exercised without a hub.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Callable

log = logging.getLogger("webcam.mgmt")


class LocalManagement:
    def __init__(self, device_id: str, on_command: Callable | None = None) -> None:
        self._device_id = device_id

    def connect(self) -> None:
        log.debug("[%s] management: local mode", self._device_id)

    def send_telemetry(self, soh: dict) -> None:
        log.debug("[%s] telemetry %s", self._device_id, json.dumps(soh))

    def close(self) -> None:
        pass


class IoTHubManagement:
    def __init__(self, device_id: str, conn_str: str, on_command: Callable | None = None) -> None:
        self._device_id = device_id
        self._conn = conn_str
        self._on_command = on_command
        self._client = None

    @classmethod
    def from_conn_dir(cls, device_id: str, conn_dir: str, on_command: Callable | None = None):
        path = os.path.join(conn_dir, f"{device_id}.conn")
        if not os.path.exists(path):
            raise FileNotFoundError(
                f"no connection string for {device_id} at {path}; run "
                f"scripts/register_sensors.py or set WEBCAM_MGMT_MODE=local"
            )
        with open(path) as fh:
            return cls(device_id, fh.read().strip(), on_command)

    def connect(self) -> None:
        from azure.iot.device import IoTHubDeviceClient, MethodResponse

        self._client = IoTHubDeviceClient.create_from_connection_string(self._conn)

        def _on_method(request):
            payload = request.payload if isinstance(request.payload, dict) else {}
            if self._on_command:
                self._on_command(request.name, payload)
            self._client.send_method_response(
                MethodResponse.create_from_method_request(request, 200, {"accepted": True})
            )

        self._client.on_method_request_received = _on_method
        self._client.connect()
        log.info("[%s] management: connected to IoT Hub", self._device_id)

    def send_telemetry(self, soh: dict) -> None:
        from azure.iot.device import Message

        msg = Message(json.dumps(soh))
        msg.content_type = "application/json"
        msg.content_encoding = "utf-8"
        msg.custom_properties["kind"] = "soh"
        self._client.send_message(msg)

    def close(self) -> None:
        if self._client is not None:
            self._client.shutdown()
            self._client = None


def build_management(cfg, device_id: str, on_command: Callable | None = None):
    if cfg.management.mode == "iothub":
        return IoTHubManagement.from_conn_dir(device_id, cfg.management.conn_dir, on_command)
    return LocalManagement(device_id, on_command)
