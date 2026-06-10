"""Tamper-evident-ish audit trail of auth + user-admin actions.

Every login (success/failure), logout, and user-management mutation is recorded
with actor, action, target, source IP, and timestamp. Prod writes to the Cosmos
``audit`` container (durable, long TTL); local dev logs only. Always also emits a
structured log line so the events show in container logs regardless of backend.

This is security telemetry — writes are best-effort and never block the action,
but a failed write is logged loudly.
"""

from __future__ import annotations

import logging
import time
import uuid

log = logging.getLogger("admin.audit")


class AuditLog:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    async def connect(self) -> None:
        if not self._cfg.cosmos_endpoint:
            log.info("audit: log-only (no cosmos)")
            return
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.audit_container)
        log.info("audit: cosmos %s/%s", self._cfg.cosmos_database, self._cfg.audit_container)

    async def record(self, *, actor: str, action: str, target: str = "",
                     detail: str = "", ip: str = "", ok: bool = True) -> None:
        now = int(time.time() * 1000)
        # Always emit a log line (shows in container console regardless of sink).
        log.info("AUDIT actor=%s action=%s target=%s ok=%s ip=%s %s",
                 actor or "-", action, target or "-", ok, ip or "-", detail)
        if self._container is None:
            return
        doc = {
            "id": uuid.uuid4().hex,
            "actor": (actor or "-").lower(),
            "action": action,
            "target": target,
            "detail": detail,
            "ip": ip,
            "ok": ok,
            "ts_ms": now,
            "ttl": self._cfg.audit_ttl_seconds,
        }
        try:
            await self._container.upsert_item(doc)
        except Exception as e:  # pragma: no cover
            log.error("AUDIT WRITE FAILED action=%s actor=%s: %s", action, actor, e)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()
        self._client = self._container = self._credential = None
