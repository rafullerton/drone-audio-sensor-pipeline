#!/usr/bin/env python3
"""Reflect the Blob Finalizer's REAL landing backlog into Redis for the admin
Pipeline Status page.

WHY: the page's `gov.backlog` comes from `gov:stats.inbound_backlog`, written by
the gov_receiver dispatcher. With `RECV_BLOB_CONSUME_ENABLED=false` the
dispatcher no longer runs, so that number freezes — on 2026-08-09 it read 11,147
while the landing container actually held 347,862 zips (31x low, 13.7 h stale)
and looked reassuring. The finalizer now owns that container, but the admin is
deliberately Redis-only and cannot reach `govinboundmchmr` or the job queues at
all, so nothing in-cluster can measure it.

Like scripts/scale_reflector.py, this runs OFF-box (launchd/cron) with the
operator's `az` login and writes a hash the page reads. If it stops running the
page shows the reflection's age and degrades to "unknown" rather than to a stale
number presented as current.

    scripts/.venv/bin/python scripts/finalizer_reflector.py

Redis hash `pipeline:finalizer`:
    landing_blobs   zips sitting in govinboundmchmr/inbound (root level)
    landing_at      epoch ms when landing_blobs was measured
    queue_jobs      blob-finalizer-jobs depth      (backfill path)
    queue_live      blob-finalizer-live-jobs depth (live path)
    recovery_blobs  verified raw copies in dronefinalizerrawmchmr/raw-recovery
    quarantine      quarantined raw copies
    at              epoch ms of this run
"""
from __future__ import annotations

import itertools
import json
import subprocess
import sys
import time

RG = "BattleLabAFTAC"
LANDING_ACCT, LANDING_CONTAINER = "govinboundmchmr", "inbound"
RAW_ACCT = "dronefinalizerrawmchmr"
QUEUE_ACCT = "dronefinalizerqmchmr"
REDIS_HOST = "drone-audio-redis-mchmr.redis.cache.usgovcloudapi.net"
# Counting the landing container is a full enumeration. It is the only accurate
# option: the Azure BlobCount metric lags ~1 h, and this backlog moves ~26k/h, so
# the metric read 264,963 while the true count was 347,862.
MAX_ENUMERATE = 2_000_000


def _key(account: str) -> str:
    return subprocess.check_output(
        ["az", "storage", "account", "keys", "list", "-g", RG, "-n", account,
         "--query", "[0].value", "-o", "tsv"], text=True).strip()


def _redis_key() -> str:
    return subprocess.check_output(
        ["az", "redis", "list-keys", "-g", RG, "-n", "drone-audio-redis-mchmr",
         "--query", "primaryKey", "-o", "tsv"], text=True).strip()


def landing_count(key: str) -> tuple[int, int]:
    """Root-level *.zip count. Uses the same delimited listing the receiver's
    dispatcher uses, so prefixed archives (held/, backfill-*/) are excluded and
    the number matches what actually queues for processing."""
    from azure.storage.blob import BlobPrefix, BlobServiceClient
    cc = BlobServiceClient(f"https://{LANDING_ACCT}.blob.core.usgovcloudapi.net",
                           credential=key).get_container_client(LANDING_CONTAINER)
    n = 0
    walker = cc.walk_blobs(delimiter="/", results_per_page=5000)
    for b in itertools.islice(walker, 0, MAX_ENUMERATE):
        if isinstance(b, BlobPrefix):
            continue
        if b.name.lower().endswith(".zip"):
            n += 1
    return n, int(time.time() * 1000)


def container_count(key: str, account: str, container: str) -> int:
    from azure.storage.blob import BlobServiceClient
    cc = BlobServiceClient(f"https://{account}.blob.core.usgovcloudapi.net",
                           credential=key).get_container_client(container)
    return sum(1 for _ in itertools.islice(
        cc.list_blobs(results_per_page=5000), 0, MAX_ENUMERATE))


def queue_depths(key: str) -> dict[str, int]:
    from azure.storage.queue import QueueServiceClient
    svc = QueueServiceClient(f"https://{QUEUE_ACCT}.queue.core.usgovcloudapi.net",
                             credential=key)
    out: dict[str, int] = {}
    for q in svc.list_queues():
        try:
            out[q.name] = int(
                svc.get_queue_client(q.name).get_queue_properties()
                .approximate_message_count or 0)
        except Exception:  # noqa: BLE001 — one bad queue must not lose the rest
            continue
    return out


def main() -> int:
    fields: dict[str, str] = {}
    try:
        lk = _key(LANDING_ACCT)
        n, at = landing_count(lk)
        fields["landing_blobs"], fields["landing_at"] = str(n), str(at)
    except Exception as e:  # noqa: BLE001
        print(f"landing count failed: {e}", file=sys.stderr)
    try:
        qd = queue_depths(_key(QUEUE_ACCT))
        fields["queue_jobs"] = str(qd.get("blob-finalizer-jobs", 0))
        fields["queue_live"] = str(qd.get("blob-finalizer-live-jobs", 0))
    except Exception as e:  # noqa: BLE001
        print(f"queue depths failed: {e}", file=sys.stderr)
    try:
        rk = _key(RAW_ACCT)
        fields["recovery_blobs"] = str(container_count(rk, RAW_ACCT, "raw-recovery"))
        fields["quarantine"] = str(container_count(rk, RAW_ACCT, "quarantine"))
    except Exception as e:  # noqa: BLE001
        print(f"recovery counts failed: {e}", file=sys.stderr)

    if not fields:
        print("nothing measured — leaving Redis untouched", file=sys.stderr)
        return 1
    fields["at"] = str(int(time.time() * 1000))

    import redis
    r = redis.Redis(host=REDIS_HOST, port=6380, password=_redis_key(), ssl=True,
                    decode_responses=True, socket_timeout=30)
    r.hset("pipeline:finalizer", mapping=fields)
    print(json.dumps(fields, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
