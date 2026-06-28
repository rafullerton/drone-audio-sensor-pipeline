"""One reconcile pass: live heartbeat -> Cosmos ``devices`` registry, then exit.

Runs as a scheduled Container App Job (cron). Reads the ``sensors:audio``
heartbeat (one HGETALL), reads the existing ``devices`` registry, upserts only
new/changed devices (curated + locked docs preserved), and exits. Steady state =
zero writes. Passwordless via the shared managed identity (DefaultAzureCredential
+ AZURE_CLIENT_ID), matching the other services.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from device_registry_sync.config import Config
from device_registry_sync.reconcile import plan_upserts

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("device_registry_sync")


async def _read_heartbeat(redis, hash_key: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for dev, raw in (await redis.hgetall(hash_key)).items():
        try:
            doc = json.loads(raw)
        except (ValueError, TypeError):
            continue  # one malformed entry must not abort the pass
        if isinstance(doc, dict):  # valid-but-non-dict JSON (e.g. "[]") is skipped too
            out[str(dev)] = doc
    return out


async def _read_existing(container) -> dict[str, dict]:
    out: dict[str, dict] = {}
    async for doc in container.query_items(query="SELECT * FROM c", parameters=[]):
        dev = str(doc.get("device_id") or "")
        if dev:
            out[dev] = doc
    return out


async def run(cfg: Config) -> int:
    import redis.asyncio as aioredis
    from azure.cosmos.aio import CosmosClient
    from azure.identity.aio import DefaultAzureCredential

    redis = aioredis.from_url(cfg.redis_url, decode_responses=True)
    credential = DefaultAzureCredential()
    client = CosmosClient(cfg.cosmos_endpoint, credential=credential)
    try:
        container = (
            client.get_database_client(cfg.cosmos_database)
            .get_container_client(cfg.devices_container)
        )
        # Independent reads (different services, no data dependency) — run concurrently.
        heartbeat, existing = await asyncio.gather(
            _read_heartbeat(redis, cfg.heartbeat_hash),
            _read_existing(container),
        )
        upserts = plan_upserts(
            heartbeat, existing, now_ms=int(time.time() * 1000), skip_origins=cfg.skip_origins
        )
        for doc in upserts:
            await container.upsert_item(doc)
        log.info(
            "device_registry_sync: live=%d existing=%d upserted=%d",
            len(heartbeat), len(existing), len(upserts),
        )
        return 0
    finally:
        await redis.aclose()
        await client.close()
        await credential.close()


def main() -> int:
    cfg = Config()
    if not cfg.cosmos_endpoint:
        log.error("REGISTRY_SYNC_COSMOS_ENDPOINT is required")
        return 1
    return asyncio.run(run(cfg))


if __name__ == "__main__":
    raise SystemExit(main())
