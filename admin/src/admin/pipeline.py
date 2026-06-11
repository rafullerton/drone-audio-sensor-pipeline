"""Pipeline Status — live backlogs + the operator's periodic reports.

Two data sources, both in Redis (no Cosmos dependency, survives the data-plane
move): live stream depths queried on each page load, and the last few narrative
reports the operator (Claude) POSTs every ~30 min. The page is meant to be read
from a network where Claude itself isn't reachable.
"""

from __future__ import annotations

import json
import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("admin.pipeline")

# Whole-pipeline streams, in flow order. caps mirror the producers' MAXLEN so we
# can show "% of cap" (a stream pinned at its cap = downstream can't keep up).
STREAMS = [
    ("audio_bursts_raw", None),
    ("audio_bursts", 2000),
    ("audio_bursts_8k", 2000),
    ("detection_candidates", 5000),
    ("detections", None),
]
REPORTS_KEY = "pipeline:reports"
REPORTS_KEEP = 10

# vCPU per replica per app — for the cost estimate off the live provisioned count.
CPU_PER_APP = {
    "ast-filter": 0.5, "detector": 1.0, "validator": 0.5, "resampler": 0.5,
    "archiver": 0.5, "tak-publisher": 0.25, "ingest": 0.5,
}
# Rate card (commercial; Gov ~1.3x). Container Apps active vCPU $62.2/mo, mem
# $7.78/GiB-mo; reserved D8s_v5 ~$170/mo (1-yr) per 8 vCPU + ~$73/mo AKS; ~$120/mo
# fixed services. Mirrors docs/COST_MODEL.md and the operator's crossover analysis.
_FIXED_MO = 120.0
_GOV = 1.3


def cost_estimate(servers: list[dict]) -> dict | None:
    """Annual cost at the CURRENTLY provisioned footprint: Container Apps vs a
    reserved-VM (AKS) alternative, with the savings (the KEDA-vs-VM crossover)."""
    if not servers:
        return None
    import math
    vcpu = sum(s["replicas"] * CPU_PER_APP.get(s["app"], 0.5) for s in servers)
    mem = 2 * vcpu
    ca_mo = vcpu * 62.2 + mem * 7.78 + _FIXED_MO
    n_vms = max(1, math.ceil(vcpu / 8))
    vm_mo = 170 * n_vms + 73 + _FIXED_MO
    ca = round(ca_mo * 12 * _GOV)
    vm = round(vm_mo * 12 * _GOV)
    return {
        "vcpu": round(vcpu, 2), "n_vms": n_vms,
        "ca_yr_gov": ca, "vm_yr_gov": vm,
        "savings_yr_gov": ca - vm, "crossed": vm < ca,
    }


class PipelineStatus:
    def __init__(self, cfg) -> None:
        self._url = cfg.redis_url
        self._client: aioredis.Redis | None = None

    async def _redis(self) -> aioredis.Redis:
        if self._client is None:
            self._client = aioredis.from_url(self._url, decode_responses=True)
        return self._client

    async def backlogs(self) -> list[dict]:
        r = await self._redis()
        rows = []
        for stream, cap in STREAMS:
            try:
                xlen = await r.xlen(stream)
            except Exception:
                continue
            groups = []
            try:
                for g in await r.xinfo_groups(stream):
                    groups.append({"name": g.get("name"), "pending": int(g.get("pending") or 0)})
            except Exception:
                pass
            rows.append({
                "stream": stream, "xlen": xlen, "cap": cap,
                "pct": round(100 * xlen / cap) if cap else None,
                "groups": groups,
            })
        return rows

    async def reports(self, n: int = 3) -> list[dict]:
        r = await self._redis()
        try:
            return [json.loads(x) for x in await r.lrange(REPORTS_KEY, 0, n - 1)]
        except Exception:
            return []

    async def add_report(self, report: dict) -> None:
        report.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        r = await self._redis()
        await r.lpush(REPORTS_KEY, json.dumps(report))
        await r.ltrim(REPORTS_KEY, 0, REPORTS_KEEP - 1)

    @staticmethod
    def live_rec(backlogs: list[dict]) -> dict:
        """A simple, always-fresh recommendation from the live depths — so the
        page says something useful even between operator reports."""
        for b in backlogs:
            if b["stream"] == "detection_candidates" and (b["pct"] or 0) >= 95:
                return {"level": "warn", "text": "Candidate stream at cap — validator saturated. Check validator replicas vs max; raise the ceiling if pinned."}
        for b in backlogs:
            for g in b["groups"]:
                if g["name"] == "archiver" and g["pending"] > 50_000:
                    return {"level": "warn", "text": "Archiver pending very high — likely an ack leak. Check the archiver."}
        for b in backlogs:
            if b["cap"] and (b["pct"] or 0) >= 80:
                return {"level": "watch", "text": f"{b['stream']} at {b['pct']}% of cap — watch for downstream backup."}
        return {"level": "ok", "text": "All pipeline streams nominal."}

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                pass
