"""Pending-enrollment queue for the admin "accept phones" page.

Reads the Cosmos `pending_enrollments` queue ingest writes when a phone registers
without a valid OTP (Case 2 field-claim / Case 3 anomaly). **Approve** binds the
phone's generated `kid` to an operator-assigned `device_id` — writing the active
`device_keys` record + `device_slots` pointer (the production identity) and clearing
the pending row. **Reject** drops it. This is the manual-approval path; OTP-batch
(Knox) phones auto-accept in ingest and never appear here.
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("admin.pending")

# Approved phones get a multi-day key so they're stable; KeyRotator rolls them
# before expiry. (Short TTLs are for rotation TESTING, not steady-state phones.)
APPROVE_KEY_TTL_S = 7 * 24 * 3600


class PendingRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._pending = None
        self._keys = None
        self._slots = None

    async def connect(self) -> None:
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._cred = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._cred)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._pending = db.get_container_client(self._cfg.cosmos_pending_container)
        self._keys = db.get_container_client(self._cfg.cosmos_keys_container)
        self._slots = db.get_container_client(self._cfg.cosmos_slots_container)
        log.info("pending-enrollment queue -> %s/%s", self._cfg.cosmos_database,
                 self._cfg.cosmos_pending_container)

    async def list_pending(self) -> list[dict]:
        if self._pending is None:
            return []
        out = []
        async for d in self._pending.read_all_items():
            out.append(d)
        return sorted(out, key=lambda d: d.get("first_seen", 0), reverse=True)

    class IncidentNotApprovable(Exception):
        """An otp_incident row is a clone/replay flag — reject-only, never approvable."""

    async def approve(self, kid: str, device_id: str, by: str = "") -> str:
        """Bind kid -> device_id: active key + slot pointer, then clear the pending row."""
        p = await self._pending.read_item(kid, partition_key=kid)
        if p.get("reason") == "otp_incident":
            # Same OTP, different key — a clone/relay race. Approving binds a key the
            # legit phone discarded (phantom). These are reject-only.
            raise self.IncidentNotApprovable(kid)
        now = int(time.time())
        await self._keys.upsert_item({
            "id": kid, "kid": kid, "device_id": device_id,
            "public_key_jwk": p.get("public_key_jwk", {}),
            "status": "active",
            "attestation_level": p.get("attestation_level", ""),
            "enrolled_at": now, "expires_at": now + APPROVE_KEY_TTL_S,
            "approved_by": by,
        })
        await self._slots.upsert_item({
            "id": device_id, "device_id": device_id, "active_kid": kid, "pending_kid": None,
        })
        await self._pending.delete_item(kid, partition_key=kid)
        log.info("approved kid=%s -> device_id=%s by=%s", kid[:12], device_id, by)
        return device_id

    async def reject(self, kid: str, by: str = "") -> None:
        try:
            await self._pending.delete_item(kid, partition_key=kid)
            log.info("rejected/removed pending kid=%s by=%s", kid[:12], by)
        except Exception as exc:  # noqa: BLE001
            log.warning("reject failed for %s: %s", kid, exc)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if getattr(self, "_cred", None) is not None:
            await self._cred.close()
