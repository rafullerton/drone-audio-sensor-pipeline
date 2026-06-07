"""Voice-removal events recorded as kind=voice detections in Cosmos.

These are visible in the detection store/dashboard (auditable: which sensor, when,
how confident) but are NEVER placed on the `detections` Redis stream the TAK
publisher reads — so voice is "a detection, not going to TAK". Passwordless via
the shared managed identity (DefaultAzureCredential selects AZURE_CLIENT_ID).
Best-effort: a Cosmos hiccup must never break the filter.
"""

from __future__ import annotations

import logging
import time
import uuid

log = logging.getLogger("ast.cosmos")


class VoiceStore:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.cosmos
        self._client = None
        self._container = None
        self._active = False

    async def connect(self) -> None:
        if not self._cfg.enabled or not self._cfg.endpoint:
            log.info("cosmos voice store disabled (no endpoint)")
            return
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._client = CosmosClient(self._cfg.endpoint, credential=DefaultAzureCredential())
        db = self._client.get_database_client(self._cfg.database)
        self._container = db.get_container_client(self._cfg.container)
        self._active = True
        log.info("cosmos voice store connected: %s/%s/%s",
                 self._cfg.endpoint, self._cfg.database, self._cfg.container)

    async def write_voice(self, fields: dict, voice_score: float,
                          model_name: str = "silero-vad") -> None:
        if not self._active:
            return

        def s(k: bytes, default: str = "") -> str:
            v = fields.get(k)
            return v.decode(errors="replace") if isinstance(v, (bytes, bytearray)) else (v or default)

        def f(k: bytes):
            try:
                return float(s(k))
            except (TypeError, ValueError):
                return None

        origin = s(b"origin", "device")
        doc = {
            "id": uuid.uuid4().hex,
            "device_id": s(b"device_id"),  # partition key
            "kind": "voice",               # NOT a drone detection; excluded from TAK
            "confirmed": False,
            "origin": origin,
            "site": s(b"site"),
            "seq": s(b"seq"),
            "captured_ms": f(b"captured_ms"),
            "confirmed_ms": int(time.time() * 1000),  # when voice was removed
            "lat": f(b"lat"),
            "lon": f(b"lon"),
            "voice_score": voice_score,
            "model_name": model_name,   # the actual voice gate (e.g. silero-vad)
            "reason": "voice",
            "ttl": self._cfg.ttl_for(origin),
        }
        try:
            await self._container.upsert_item(doc)
        except Exception as e:  # pragma: no cover
            log.warning("cosmos voice write failed for %s: %s", doc.get("device_id"), e)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None
            self._active = False
