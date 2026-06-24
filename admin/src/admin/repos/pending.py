"""Pending-enrollment queue for the admin "accept phones" page.

Reads the Cosmos `pending_enrollments` queue ingest writes when a phone registers
without a valid OTP (Case 2 field-claim / Case 3 anomaly). **Approve** takes a site
name, auto-assigns the next sequential GRANITE-<SITE>-<N> device ID from the same
ETag-guarded counter as the ingest service, binds the kid, and clears the pending row.
**Reject** drops it. OTP-batch (Knox) phones auto-accept in ingest and never appear here.
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("admin.pending")

# Approved phones get a multi-day key so they're stable; KeyRotator rolls them
# before expiry. (Short TTLs are for rotation TESTING, not steady-state phones.)
APPROVE_KEY_TTL_S = 90 * 24 * 3600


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

    async def _claim_device_id(self, site: str, codeword: str) -> str:
        """Atomically increment the per-site counter and return <CODEWORD>-<NNN>.

        Mirrors cosmos_registry._claim_device_id using the same ETag-guarded
        conditional replace so admin approvals and OTP redemptions share the counter.
        """
        from azure.core import MatchConditions
        from azure.cosmos.exceptions import CosmosAccessConditionFailedError, CosmosResourceNotFoundError
        site_pk = f"_site:{site}"
        counter_id = f"_counter:{site}"
        for _ in range(10):
            try:
                doc = await self._slots.read_item(counter_id, partition_key=site_pk)
            except CosmosResourceNotFoundError:
                doc = None
            if doc is None:
                seq = 1
                try:
                    await self._slots.create_item({
                        "id": counter_id, "device_id": site_pk,
                        "type": "counter", "site": site, "seq": seq,
                    })
                    return f"{codeword}-{seq:03d}"
                except Exception:
                    continue  # lost creation race; retry
            else:
                seq = doc.get("seq", 0) + 1
                doc["seq"] = seq
                etag = doc.get("_etag", "")
                try:
                    await self._slots.replace_item(
                        counter_id, doc, etag=etag,
                        match_condition=MatchConditions.IfNotModified,
                    )
                    return f"{codeword}-{seq:03d}"
                except CosmosAccessConditionFailedError:
                    continue  # lost increment race; retry
        raise RuntimeError(f"failed to claim device ID for site {site!r}")

    async def approve(self, kid: str, site: str, device_name: str = "", by: str = "") -> str:
        """Assign a device ID for site, bind kid, clear the pending row.

        Device IDs are <CODEWORD>-<...> — the site name is never embedded. With a
        device_name the ID is <CODEWORD>-<DEVICE_NAME> (no counter bump); otherwise
        the next sequential <CODEWORD>-<NNN> is auto-assigned.
        """
        from ..site import codeword_for
        p = await self._pending.read_item(kid, partition_key=kid)
        if p.get("reason") == "otp_incident":
            # Same OTP, different key — a clone/relay race. These are reject-only.
            raise self.IncidentNotApprovable(kid)
        codeword = codeword_for(site)
        if device_name:
            device_id = f"{codeword}-{device_name.upper()}"
        else:
            device_id = await self._claim_device_id(site, codeword)
        now = int(time.time())
        await self._keys.upsert_item({
            "id": kid, "kid": kid, "device_id": device_id, "site": site,
            "public_key_jwk": p.get("public_key_jwk", {}),
            "status": "active",
            "attestation_level": p.get("attestation_level", ""),
            "enrolled_at": now, "expires_at": now + APPROVE_KEY_TTL_S,
            "approved_by": by,
        })
        await self._slots.upsert_item({
            "id": device_id, "device_id": device_id, "site": site,
            "active_kid": kid, "pending_kid": None,
        })
        await self._pending.delete_item(kid, partition_key=kid)
        log.info("approved kid=%s -> device_id=%s site=%s by=%s", kid[:12], device_id, site, by)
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
