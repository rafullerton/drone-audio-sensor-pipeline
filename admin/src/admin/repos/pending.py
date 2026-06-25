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
        # Durable history sources for the never-reuse check: the audio archive
        # catalog (Cosmos, partitioned by /device_id) + recent Redis sensor state.
        self._catalog = db.get_container_client(self._cfg.replay_catalog_container)
        self._r = None
        try:
            import redis.asyncio as aioredis
            self._r = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
        except Exception as e:  # noqa: BLE001 — reuse check degrades, approvals still work
            log.warning("redis unavailable for device-id reuse check: %s", e)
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

    async def _device_id_ever_used(self, device_id: str) -> bool:
        """True if device_id exists now OR ever did — across the live registry
        (slot), the durable audio archive (``audio_catalog``), and recent Redis
        sensor state (``sensors:soh`` / ``sensors:keystate``). The counter alone is
        not trusted: it can be reset/deleted and re-issue ``<CODEWORD>-001``, which
        would conflate a brand-new phone with a retired one's archived audio,
        detections, and SoH history. Stores that error are logged and skipped
        (best-effort) so an outage doesn't block approvals — Cosmos (same account
        as the counter) is the authoritative durable check.
        """
        from azure.cosmos.exceptions import CosmosResourceNotFoundError
        # live registry slot
        try:
            await self._slots.read_item(device_id, partition_key=device_id)
            return True
        except CosmosResourceNotFoundError:
            pass
        except Exception as e:  # noqa: BLE001
            log.warning("reuse check: slot read failed for %s: %s", device_id, e)
        # durable archive: any hourly-FLAC catalog doc for this device id
        if getattr(self, "_catalog", None) is not None:
            try:
                q = "SELECT TOP 1 c.id FROM c WHERE c.device_id=@d"
                params = [{"name": "@d", "value": device_id}]
                async for _ in self._catalog.query_items(
                        query=q, parameters=params, partition_key=device_id):
                    return True
            except Exception as e:  # noqa: BLE001
                log.warning("reuse check: archive query failed for %s: %s", device_id, e)
        # recent Redis sensor state (covers devices active but not yet archived)
        if getattr(self, "_r", None) is not None:
            try:
                if (await self._r.hexists("sensors:soh", device_id)
                        or await self._r.hexists("sensors:keystate", device_id)):
                    return True
            except Exception as e:  # noqa: BLE001
                log.warning("reuse check: redis check failed for %s: %s", device_id, e)
        return False

    async def _next_free_seq(self, codeword: str, after: int) -> int:
        """First seq > `after` whose <CODEWORD>-<NNN> was never used (scans past
        retired names so the counter self-heals even if reset)."""
        seq = after + 1
        for _ in range(10_000):
            if not await self._device_id_ever_used(f"{codeword}-{seq:03d}"):
                return seq
            seq += 1
        raise RuntimeError(f"no free device id for {codeword} after {after}")

    async def _claim_device_id(self, site: str, codeword: str) -> str:
        """Return the next NEVER-USED <CODEWORD>-<NNN> and advance the per-site
        counter to it (ETag-guarded, shared with cosmos_registry). Scans forward
        past any retired name (slot/archive/redis) so an id is never reused.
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
            seq = await self._next_free_seq(codeword, doc.get("seq", 0) if doc else 0)
            if doc is None:
                try:
                    await self._slots.create_item({
                        "id": counter_id, "device_id": site_pk,
                        "type": "counter", "site": site, "seq": seq,
                    })
                    return f"{codeword}-{seq:03d}"
                except Exception:
                    continue  # lost creation race; retry
            else:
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
        if getattr(self, "_r", None) is not None:
            try:
                await self._r.aclose()
            except Exception:  # noqa: BLE001
                pass
        if self._client is not None:
            await self._client.close()
        if getattr(self, "_cred", None) is not None:
            await self._cred.close()
