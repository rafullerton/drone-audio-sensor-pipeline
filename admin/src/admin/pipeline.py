"""Pipeline Status — live backlogs + the operator's periodic reports.

Two data sources, both in Redis (no Cosmos dependency, survives the data-plane
move): live stream depths queried on each page load, and the last few narrative
reports an LLM operator POSTs every ~30 min. The page is meant to be read from a
network where the LLM operator itself isn't reachable.
"""

from __future__ import annotations

import json
import logging
import os
import time

import redis.asyncio as aioredis

log = logging.getLogger("admin.pipeline")

# Whole-pipeline streams, in flow order. caps mirror the producers' MAXLEN.
# NOTE: XLEN-at-cap is NOT backlog. Acked entries stay in the stream until the
# MAXLEN trim, so any stream that has ever seen cap-many entries reads 100% full
# forever. The signal that a consumer can't keep up is each group's LAG — the
# time between the newest stream entry and the group's last-delivered entry
# (both encoded in the entry ids) — computed per group in backlogs().
# caps MIRROR the producers' live MAXLEN env (the admin can't read them — no
# mgmt-plane role) — keep in sync by hand on a maxlen change. Reverted to
# steady-state 2026-06-12 (the 1k-test bumps to 6000/raw were rolled back with
# the teardown). detections is small (no audio) so it rides a high 10k cap.
STREAMS = [
    # audio_bursts_raw retired: the voice gate is a parallel consumer group on
    # audio_bursts now, not a relay from a pre-filter stream.
    ("audio_bursts", 10000),              # ingest INGEST_REDIS_MAXLEN=10000 (verified live 2026-07-02)
    ("audio_bursts_owa", 10000),          # effective live cap: gov workers XADD RECV_MAXLEN=10000
    ("detection_candidates", 5000),       # detector CANDIDATES_MAXLEN default 5000
    ("detection_candidates_16k", 5000),   # Specter detector-16k -> validator-specter
    ("detections", 10000),                # validator DETECTIONS_MAXLEN default 10000
    ("detections_specter", 10000),        # Specter validator output (kept off `detections`)
]
# Kilo 8k comparison path removed for good 2026-07-12: detector-8k app deleted;
# audio_bursts_8k + detections_kilo streams deleted. (No buffer streams remain.)
BUFFER_STREAMS = set()
REPORTS_KEY = "pipeline:reports"
REPORTS_KEEP = 10

# Gov blob-ingress panel: the receiver's stats hash (written best-effort by
# gov_receiver._stat) + freshness thresholds. Poller heartbeats every ~3 s, so
# >60 s without one means the receiver is down/stuck; a packet within 15 min
# counts as "actively receiving" (the sender batches, so minutes-quiet is normal).
GOV_STATS_KEY = "gov:stats"
GOV_POLL_STALE_MS = 60_000
GOV_ACTIVE_MS = 15 * 60_000
# Inbound root .zips queued (dispatcher lists the container each poll). Recalibrated
# 2026-07-19 for the dispatch+worker architecture: gov-worker autoscales on this
# backlog (azure-blob KEDA, 1-8 replicas) and each zip takes ~2 s to download, so the
# fleet's in-flight working set NORMALLY sits ~100-400 under sustained OCONUS load —
# that's healthy, not an alarm (the old 80/300 were the serial poller's ~25-50
# sawtooth era). WATCH = genuinely building past the normal band; BAD = a real
# runaway (inbound sustainedly beating 8-worker throughput), still well short of the
# audio_bursts_owa 10k cap, which the owa detector keeps drained anyway.
GOV_BACKLOG_WATCH = 500
GOV_BACKLOG_BAD = 1500

# Live running-replica counts are derived from Redis, NOT the Azure management
# plane: the admin has no Container Apps read role (this RG has no
# role-assignment rights), and the page is deliberately Redis-only. Each replica
# registers a unique hostname consumer in its stage's consumer group, so the
# count of *active* consumers (idle below SERVER_IDLE_MAX_MS — dead/scaled-down
# replicas leave stale group entries that age out) ≈ running replicas. The min/max
# below are STATIC FALLBACKS only: servers() overlays LIVE min/max/replicas read
# from Redis `pipeline:scale`, which the off-box scale-reflector
# (scripts/scale_reflector.py) refreshes from the management plane — the admin
# itself still has no Container Apps read role. `stream`/`group` stay the source of
# the live running count for these Redis-stream stages.
SERVER_GROUPS = [
    {"app": "voice-filter",      "stream": "audio_bursts",             "group": "ast",               "min": 2, "max": 6},
    {"app": "detector",          "stream": "audio_bursts",             "group": "detector",          "min": 2, "max": 6},
    {"app": "detector-16k",      "stream": "audio_bursts",             "group": "detector-16k",      "min": 1, "max": 3},
    {"app": "resampler",         "stream": "audio_bursts",             "group": "resampler",         "min": 1, "max": 3},
    {"app": "archiver",          "stream": "audio_bursts",             "group": "archiver",          "min": 1, "max": 2},
    {"app": "archiver-owa",      "stream": "audio_bursts_owa",         "group": "archiver",          "min": 1, "max": 1},
    {"app": "validator",         "stream": "detection_candidates",     "group": "validator",         "min": 2, "max": 4},
    {"app": "validator-specter", "stream": "detection_candidates_16k", "group": "validator-specter", "min": 1, "max": 3},
    {"app": "tak-publisher",     "stream": "detections",               "group": "tak-publisher",     "min": 1, "max": 2},
    # OWA pipeline (Thrifty): scale-to-zero (min 0), wakes on audio_bursts_owa data.
    # At 0 replicas with an empty ring it reads "idle" (not DOWN) — expected until
    # an OCONUS gov station streams.
    {"app": "detector-owa",      "stream": "audio_bursts_owa",         "group": "owa",               "min": 0, "max": 2},
]
# "Freshly read" threshold for the Idle column colouring: a live consumer that
# just processed reads well under this; a long-quiet (no new work) or stuck one
# reads over it. NOT used to derive the running count anymore (that under-reported
# live-but-quiet consumers to zero) — Running is now the REGISTERED consumer count.
SERVER_IDLE_FRESH_MS = 30_000

# A stage with 0 registered consumers is only DOWN if there is actually work it
# is failing to do: unacked pending entries, OR undelivered stream lag beyond
# this. Otherwise it's merely IDLE — the pipeline has no input (all delivered +
# acked, stream quiet) and the maintenance sweep has removed the idle replicas'
# consumer registrations; they re-register on the next burst. Without this,
# every quiet stage read as red "DOWN" during normal idle periods.
SERVER_DOWN_LAG_S = 60.0

# vCPU per replica for the stream-consumer apps in SERVER_GROUPS (the cost sums
# these x live replicas). Revalidated against `az containerapp list` 2026-07-12:
# detector-owa 1.0->2.0 (memory-OOM bump), validator + validator-specter 1.0->0.5
# (they run at 0.5), ast-filter -> voice-filter (rename). detector-8k (Kilo 8k
# comparison) DELETED for good 2026-07-12.
CPU_PER_APP = {
    "voice-filter": 0.5, "detector": 1.0, "detector-16k": 1.0, "detector-owa": 2.0,
    "validator": 0.5,
    "validator-specter": 0.5, "resampler": 0.5, "archiver": 0.5, "archiver-owa": 2.0,
    "tak-publisher": 0.25,
    "gov-receiver": 0.5, "gov-worker": 0.5,   # in `servers` now → counted live per replica
}
# Fixed-footprint apps absent from `servers` (not stream consumers): admin 2.0 +
# ingest 0.5 + quarantine-watch 0.25 + tracker 0.25. gov-receiver/gov-worker are now
# IN `servers`, so they're counted live (reflected replicas) in cost_estimate rather
# than assumed here. (qst is a co-tenant; excluded.)
FIXED_OTHER_VCPU = 3.0
# Rate card (commercial; Gov ~1.3x). Container Apps active vCPU $62.2/mo, mem
# $7.78/GiB-mo; reserved D8s_v5 ~$170/mo (1-yr) per 8 vCPU + ~$73/mo AKS; ~$120/mo
# fixed services. Mirrors docs/COST_MODEL.md and the operator's crossover analysis.
_FIXED_MO = 120.0
_GOV = 1.3
# All-in year-1 Gov run-rate from docs/COST_MODEL.md's scaling table:
#   monthly(Gov) = fixed baseline + per-sensor (compute ~0.025 vCPU + platform
#   Cosmos/Storage/Log-Analytics + audio archive).
# Reproduces the table (10→$559, 100→$1.03k, 300→$2.07k, 500→$3.1k, 1000→$5.7k/mo).
# The per-sensor slope is exactly the storage/platform/archive growth the
# compute-only CA/VM figures OMIT — which is why they run lower.
_ALLIN_BASE_MO_GOV = 511.0
_ALLIN_PER_SENSOR_MO_GOV = 5.19
_PROJECT_SENSORS = 1000
# Compute-only sizing for the reserved-VM (pre-allocated) alternative at a
# 1,000-sensor fleet: always-on floor + measured per-sensor hot-path vCPU.
_BASELINE_VCPU = 10.0
_PER_SENSOR_VCPU = 0.025
# Idle-aware Container Apps compute: the warm min-replica baseline (10 vCPU /
# 20 GiB) bills at the IDLE rate — COST_MODEL.md floor ~$259/mo commercial — and
# each sensor's hot-path load bills at the ACTIVE all-in rate (active vCPU $62.2 +
# its 2 GiB mem $15.56 = $77.76/vCPU-mo). Billing the whole footprint at the active
# rate (the old model) over-charged idle replicas ~3× and pushed the compute-only
# figure ABOVE the all-in run-rate — impossible, since compute is a subset of it.
_CA_IDLE_FLOOR_MO = 259.0
_ACTIVE_PER_VCPU_MO = 77.76


def _server_status(replicas, pending: int, lag_s, mn: int, mx: int) -> str:
    """Stage status for the pipeline page. Distinguishes real DOWN (0 consumers
    WITH work waiting) from IDLE (0 consumers, caught up, no input) so a quiet
    pipeline doesn't read as an outage. See SERVER_DOWN_LAG_S."""
    if replicas is None:
        return "no_group"           # group never created (no traffic ever)
    if replicas == 0:
        behind = pending > 0 or (lag_s is not None and lag_s > SERVER_DOWN_LAG_S)
        return "down" if behind else "idle"
    if replicas >= mx:
        return "at_max"
    if replicas > mn:
        return "scaled_out"
    if replicas < mn:
        return "below_min"
    return "baseline"


def cost_estimate(servers: list[dict], sensor_count: int = 0) -> dict | None:
    """Annual Gov cost for the fleet: the all-in run-rate (compute + platform +
    archive) plus the compute-only Container-Apps-vs-reserved-VM comparison, for
    the current fleet and a 1,000-sensor projection. Compute is idle-aware (warm
    baseline at the idle rate, per-sensor load at the active rate), so the
    compute-only figures always stay BELOW the all-in run-rate they're part of."""
    if not servers:
        return None
    import math
    n_now = max(0, int(sensor_count or 0))

    # LIVE always-on compute floor: reflected replica counts (`servers` rows) times
    # per-app vCPU, plus the fixed non-stream apps — so an autoscaled fleet (esp.
    # gov-worker, 6-8 replicas under OCONUS load) is billed for real, not a static
    # min. Whatever runs ABOVE the old static baseline is autoscale surge, billed at
    # the ACTIVE rate. Falls back to the static baseline if `servers` is sparse.
    live_vcpu = FIXED_OTHER_VCPU + sum(
        (s.get("running") or s.get("min") or 0) * CPU_PER_APP.get(s["app"], 0.5)
        for s in servers)
    baseline_vcpu = live_vcpu if live_vcpu > FIXED_OTHER_VCPU else _BASELINE_VCPU
    surge_vcpu = max(0.0, baseline_vcpu - _BASELINE_VCPU)

    def _allin(n):   # compute + platform + archive, Gov/yr (COST_MODEL run-rate)
        return round((_ALLIN_BASE_MO_GOV + _ALLIN_PER_SENSOR_MO_GOV * n) * 12)

    def _ca(n):      # Container Apps compute, Gov/yr — idle floor + autoscale surge + active per-sensor
        return round((_CA_IDLE_FLOOR_MO + surge_vcpu * _ACTIVE_PER_VCPU_MO
                      + _PER_SENSOR_VCPU * n * _ACTIVE_PER_VCPU_MO + _FIXED_MO) * 12 * _GOV)

    def _nvms(n):
        return max(1, math.ceil((baseline_vcpu + _PER_SENSOR_VCPU * n) / 8))

    def _vm(n):      # reserved-VM (pre-allocated) compute, Gov/yr
        return round((170 * _nvms(n) + 73 + _FIXED_MO) * 12 * _GOV)

    ca, vm = _ca(n_now), _vm(n_now)
    ca_1k, vm_1k = _ca(_PROJECT_SENSORS), _vm(_PROJECT_SENSORS)
    return {
        # all-in run-rate (what the fleet actually costs, incl. storage/archive):
        "sensor_count": n_now, "project_sensors": _PROJECT_SENSORS,
        "baseline_vcpu": round(baseline_vcpu, 1), "surge_vcpu": round(surge_vcpu, 1),
        "allin_yr_gov": _allin(n_now), "allin_yr_gov_1k": _allin(_PROJECT_SENSORS),
        # compute-only (infra choice, storage-agnostic) — reserved-VM savings:
        "ca_yr_gov": ca, "vm_yr_gov": vm, "n_vms": _nvms(n_now),
        "savings_yr_gov": ca - vm, "crossed": vm < ca,
        "ca_yr_gov_1k": ca_1k, "vm_yr_gov_1k": vm_1k, "n_vms_1k": _nvms(_PROJECT_SENSORS),
        "saves_1k": ca_1k - vm_1k, "crossed_1k": vm_1k < ca_1k,
    }


class PipelineStatus:
    def __init__(self, cfg) -> None:
        self._url = cfg.redis_url
        self._client: aioredis.Redis | None = None
        self._raw: aioredis.Redis | None = None

    async def _redis(self) -> aioredis.Redis:
        if self._client is None:
            self._client = aioredis.from_url(self._url, decode_responses=True)
        return self._client

    async def _redis_raw(self) -> aioredis.Redis:
        # XINFO STREAM replies embed the stream's first/last ENTRIES, and the
        # audio streams carry raw FLAC bytes — a decode_responses=True client
        # throws UnicodeDecodeError on them, so backlogs() uses this one.
        if self._raw is None:
            self._raw = aioredis.from_url(self._url, decode_responses=False)
        return self._raw

    async def sensor_count(self) -> int:
        """Live audio-sensor count (HLEN sensors:audio) — the fleet size the
        all-in cost run-rate scales on. Best-effort: 0 on any failure."""
        try:
            r = await self._redis()
            return int(await r.hlen("sensors:audio"))
        except Exception:  # noqa: BLE001 — cost figure is best-effort
            return 0

    async def quad_detector(self) -> dict | None:
        """Live AE + GANON gate values for the quad path (issue #175). The quad
        detector (angels-envy) and validator (Phantom) publish their config to
        `detector:config:<model>` / `validator:config:<name>` on startup; this
        reads that pair for the pipeline-page status line. None if neither
        published (e.g. before the config-publishing build is deployed)."""
        import json
        det_model = os.environ.get("ADMIN_QUAD_DETECTOR", "angels-envy")
        val_name = os.environ.get("ADMIN_QUAD_VALIDATOR", "Phantom")
        try:
            r = await self._redis()
            det_raw = await r.get(f"detector:config:{det_model}")
            val_raw = await r.get(f"validator:config:{val_name}")
        except Exception:  # noqa: BLE001 — status line is best-effort
            return None
        if not det_raw and not val_raw:
            return None
        try:
            return {"ae": json.loads(det_raw) if det_raw else None,
                    "ganon": json.loads(val_raw) if val_raw else None}
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _dec(v):
        return v.decode() if isinstance(v, bytes) else v

    @classmethod
    def _id_ms(cls, stream_id) -> int:
        try:
            return int(cls._dec(stream_id).split("-")[0])
        except (ValueError, AttributeError):
            return 0

    async def backlogs(self) -> list[dict]:
        r = await self._redis_raw()
        rows = []
        for stream, cap in STREAMS:
            try:
                xlen = await r.xlen(stream)
                info = {self._dec(k): v for k, v in (await r.xinfo_stream(stream)).items()}
            except Exception:
                continue
            newest_ms = self._id_ms(info.get("last-generated-id"))
            groups = []
            try:
                for g in await r.xinfo_groups(stream):
                    g = {self._dec(k): v for k, v in g.items()}
                    # lag = newest entry vs last delivered, by id timestamp. 0 ==
                    # caught up. This is the real "keeping up" signal (XLEN is a
                    # ring of already-consumed entries; pending counts orphans).
                    delivered_ms = self._id_ms(g.get("last-delivered-id"))
                    lag_s = max(0.0, (newest_ms - delivered_ms) / 1000) if delivered_ms else None
                    groups.append({
                        "name": self._dec(g.get("name")),
                        "pending": int(g.get("pending") or 0),
                        "lag_s": round(lag_s, 1) if lag_s is not None else None,
                    })
            except Exception:
                pass
            rows.append({
                "stream": stream, "xlen": xlen, "cap": cap,
                "pct": round(100 * xlen / cap) if cap else None,
                "groups": groups,
                "buffer": stream in BUFFER_STREAMS,
            })
        return rows

    async def servers(self) -> list[dict]:
        """Per stage: `replicas` = REGISTERED consumers in the stage's Redis group
        (each replica joins as one hostname consumer, so this ≈ live containers),
        and `idle_s` = how long since the FRESHEST replica last read the stream.

        Running is the registered count, NOT an idle-filtered count: filtering by
        idle<30s zeroed out live-but-quiet consumers (a stage with no new work —
        e.g. no candidates because no drones — read as 'nothing running' even
        though its containers were up and caught up). The idle signal still matters
        (a high freshest-idle = quiet or stuck), so it's surfaced as its own
        column. replicas=None means the group doesn't exist yet (no traffic ever).
        Recomputed every page load. Caveat: a just-scaled-down replica's consumer
        lingers in the group until swept, so this can briefly over-count."""
        r = await self._redis()
        # LIVE scale (min/max/replicas) reflected into Redis by the off-box
        # scale-reflector (scripts/scale_reflector.py). Per-app fall back to the
        # static SERVER_GROUPS bounds when a reflection is missing, so the page
        # degrades to its old behaviour instead of breaking.
        scale = {}
        try:
            scale = {self._dec(k): json.loads(self._dec(v))
                     for k, v in (await r.hgetall("pipeline:scale")).items()}
        except Exception:
            scale = {}
        rows = []
        for spec in SERVER_GROUPS:
            replicas = None
            idle_ms = None
            pending = 0
            lag_s = None
            try:
                cons = await r.xinfo_consumers(spec["stream"], spec["group"])
                replicas = len(cons)
                idles = [int(c.get("idle") or 0) for c in cons]
                idle_ms = min(idles) if idles else None  # freshest read across replicas
                # Backlog signals to tell real DOWN from mere IDLE: unacked
                # pending + undelivered lag (newest entry vs group's last-delivered).
                newest_ms = self._id_ms(
                    {self._dec(k): v for k, v in
                     (await r.xinfo_stream(spec["stream"])).items()}.get("last-generated-id"))
                for g in await r.xinfo_groups(spec["stream"]):
                    g = {self._dec(k): v for k, v in g.items()}
                    if self._dec(g.get("name")) != spec["group"]:
                        continue
                    pending = int(g.get("pending") or 0)
                    delivered_ms = self._id_ms(g.get("last-delivered-id"))
                    lag_s = max(0.0, (newest_ms - delivered_ms) / 1000) if delivered_ms else None
            except Exception:
                pass  # group/stream not created yet
            sc = scale.get(spec["app"]) or {}
            mn = sc["min"] if sc.get("min") is not None else spec["min"]
            mx = sc["max"] if sc.get("max") is not None else spec["max"]
            status = _server_status(replicas, pending, lag_s, mn, mx)
            # Displayed running count. Redis consumer registrations get swept
            # during idle, so a caught-up always-on app (min>=1) reads 0 consumers
            # even though Azure keeps >=min replicas alive and ready. Show the min
            # floor (marked inferred) in that case — 0 is only truthful for a
            # scale-to-zero app or a genuine DOWN.
            if replicas and replicas > 0:
                running, inferred = replicas, False
            elif status == "idle" and mn >= 1:
                running, inferred = mn, True   # up but deregistered
            else:
                running, inferred = replicas, False      # 0 (scale-to-zero/down) or None
            rows.append({
                "app": spec["app"], "replicas": replicas,
                "running": running, "running_inferred": inferred,
                "idle_s": round(idle_ms / 1000, 1) if idle_ms is not None else None,
                "idle_fresh": (idle_ms is not None and idle_ms <= SERVER_IDLE_FRESH_MS),
                "min": mn, "max": mx, "scale_live": bool(sc),
                "status": status,
            })
        # Gov feed apps (blob poller + queue workers) are NOT Redis-stream consumers,
        # so they're absent from SERVER_GROUPS — surface them from the reflected scale
        # (+ gov:worker beacons as a live-worker fallback if the reflection is stale).
        for app in ("gov-receiver", "gov-worker"):
            sc = scale.get(app) or {}
            mn = sc.get("min", 1)
            mx = sc.get("max", 8 if app == "gov-worker" else 1)
            reps = sc.get("replicas")
            if reps is None and app == "gov-worker":
                reps = 0
                try:
                    async for _k in r.scan_iter(match="gov:worker:*", count=100):
                        reps += 1
                except Exception:
                    reps = None
            rows.append({
                "app": app, "replicas": reps, "running": reps,
                "running_inferred": False, "idle_s": None, "idle_fresh": None,
                "min": mn, "max": mx, "scale_live": bool(sc),
                "status": _server_status(reps, 0, None, mn, mx),
            })
        return rows

    async def redis_health(self) -> dict:
        """Redis INSTANCE memory + evictions — the eviction wall a human should see.
        The per-stream backlogs above are consumer lag; THIS is the whole cache.
        The 2026-07-11 crisis (97% memory, allkeys-lru dropping ring data) was
        invisible on this page — nothing surfaced used_memory/evicted_keys. Azure's
        alerting metric tracks RSS vs maxmemory, which hits the wall ~15pts before
        raw used%, so we warn on rss% and hard-alarm on evicted_keys."""
        r = await self._redis()
        try:
            mem = await r.info("memory")
            stats = await r.info("stats")
        except Exception:
            return {"level": "hint", "status": "unavailable"}
        used = int(mem.get("used_memory") or 0)
        rss = int(mem.get("used_memory_rss") or 0)
        maxm = int(mem.get("maxmemory") or 0)
        evicted = int(stats.get("evicted_keys") or 0)
        used_pct = round(100 * used / maxm, 1) if maxm else None
        rss_pct = round(100 * rss / maxm, 1) if maxm else None
        out = {
            "used_mb": round(used / 1e6), "rss_mb": round(rss / 1e6),
            "max_gb": round(maxm / 1e9, 2) if maxm else None,
            "used_pct": used_pct, "rss_pct": rss_pct,
            "evicted": evicted, "policy": mem.get("maxmemory_policy") or "?",
        }
        wall = rss_pct if rss_pct is not None else used_pct
        if evicted > 0:
            out["status"], out["level"] = f"EVICTING — {evicted} keys dropped (DATA LOSS)", "bad"
        elif wall is not None and wall >= 85:
            out["status"], out["level"] = "memory critical — eviction imminent", "bad"
        elif wall is not None and wall >= 70:
            out["status"], out["level"] = "memory high", "warn"
        else:
            out["status"], out["level"] = "healthy", "good"
        return out

    async def gov_feed(self) -> dict | None:
        """Gov blob-ingress health, Redis-only: the receiver's `gov:stats` hash
        (poller liveness, zip counters, last packet/failure — written by
        gov_receiver `_stat()`) + per-station audio heartbeats (`sensors:audio`
        entries whose origin is gov). Returns None before any stats exist so the
        page can say 'no data yet' instead of rendering zeros.

        Status: POLLER STALE (no poll heartbeat >60 s — receiver down/stuck) >
        FAILURES (quarantined zips under failed/) > RECEIVING (packet <15 min) >
        QUIET (poller alive, no recent packets)."""
        r = await self._redis()
        now_ms = time.time() * 1000
        try:
            stats = await r.hgetall(GOV_STATS_KEY)
        except Exception:
            stats = {}
        stations = []
        try:
            hb = await r.hgetall("sensors:audio")
            counts = await r.hgetall("sensors:audio_count")
            for dev, raw in hb.items():
                try:
                    j = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if j.get("origin") not in ("gov", "gov-noarchive"):
                    continue
                last = int(j.get("last_ms") or 0)
                stations.append({
                    "device": dev, "site": j.get("site") or "—",
                    "age_s": round(max(0.0, (now_ms - last) / 1000), 1) if last else None,
                    "bursts": int(counts.get(dev) or 0),
                })
        except Exception:
            pass
        stations.sort(key=lambda s: s["age_s"] if s["age_s"] is not None else 1e12)
        if not stats and not stations:
            return None

        def _i(key):
            try:
                return int(stats.get(key) or 0)
            except (TypeError, ValueError):
                return 0

        last_poll, last_zip, last_fail = _i("last_poll_ms"), _i("last_zip_ms"), _i("last_fail_ms")
        age = lambda ms: round((now_ms - ms) / 1000, 1) if ms else None  # noqa: E731
        # Queue architecture (2026-07-12, PR #97): dispatch mode = one lister
        # enqueues to Storage Queue gov-inbound-events; KEDA-scaled workers
        # (drone-audio-gov-worker, 1-8 replicas) consume it. Workers beacon
        # gov:worker:<replica> (SETEX 30 s) so we can count them from Redis —
        # this admin still has no Container Apps read role.
        mode = stats.get("mode") or ("poll" if last_poll else "—")
        queue_depth = None
        if stats.get("queue_depth") not in (None, ""):
            try:
                qd = int(stats["queue_depth"])
                queue_depth = qd if qd >= 0 else None   # -1 = dispatcher couldn't read it
            except (TypeError, ValueError):
                pass
        workers_online = 0
        try:
            async for _k in r.scan_iter(match="gov:worker:*", count=100):
                workers_online += 1
        except Exception:
            pass
        out = {
            "poll_age_s": age(last_poll), "zip_age_s": age(last_zip), "fail_age_s": age(last_fail),
            "zips_ok": _i("zips_ok"), "zips_failed": _i("zips_failed"),
            "bursts_total": _i("bursts_total"),
            "backlog": _i("inbound_backlog"),  # zips listed in the container (in-flight)
            "mode": mode, "queue_depth": queue_depth, "workers_online": workers_online,
            "last_device": stats.get("last_device") or "—",
            "last_site": stats.get("last_site") or "—",
            "last_ring": stats.get("last_ring") or "—",
            "last_fail_blob": stats.get("last_fail_blob") or "",
            "stations": stations,
        }
        if last_poll and (now_ms - last_poll) > GOV_POLL_STALE_MS:
            out["status"], out["level"] = ("DISPATCHER STALE" if mode == "dispatch"
                                           else "POLLER STALE"), "bad"
        elif mode == "dispatch" and workers_online == 0:
            # Dispatcher is enqueuing but nothing is consuming — the queue (and
            # container) will build until KEDA/worker replicas come back.
            out["status"], out["level"] = "NO WORKERS — queue unconsumed", "bad"
        elif last_fail and (now_ms - last_fail) <= GOV_ACTIVE_MS:
            out["status"], out["level"] = "FAILURES — zips parked in the quarantine container", "warn"
        elif out["backlog"] >= GOV_BACKLOG_BAD:
            # Runaway: inbound sustainedly beats the maxed (8-replica) worker fleet —
            # the container climbs toward the audio_bursts_owa 10k cap risk.
            out["status"], out["level"] = (
                f"GOV BACKLOG RUNAWAY — {out['backlog']} zips queued (workers maxed, data-loss risk)", "bad")
        elif out["backlog"] >= GOV_BACKLOG_WATCH:
            # Above the fleet's normal ~100-400 in-flight working set — building past
            # what the current gov-worker autoscale is draining. Watch, not a crisis.
            out["status"], out["level"] = (
                f"BACKLOG BUILDING — {out['backlog']} zips queued (above normal working set)", "warn")
        elif last_zip and (now_ms - last_zip) <= GOV_ACTIVE_MS:
            out["status"], out["level"] = "RECEIVING", "good"
        elif last_poll:
            out["status"], out["level"] = "QUIET (poller alive, no recent packets)", "hint"
        else:
            out["status"], out["level"] = "no receiver stats yet (pre-stats image?)", "hint"
        return out

    async def finalizer_feed(self) -> dict | None:
        """Blob Finalizer landing backlog, from the `pipeline:finalizer` hash.

        The gov panel's `backlog` comes from `gov:stats.inbound_backlog`, written
        by the gov_receiver dispatcher. Once the finalizer took over the landing
        container and `RECV_BLOB_CONSUME_ENABLED` went false, that field froze —
        it read 11,147 while the container held 347,862 (31x low, 13.7 h stale).
        The admin cannot reach `govinboundmchmr` or the job queues, so
        scripts/finalizer_reflector.py measures it off-box and writes here.

        Returns None when the reflector has never run, so the page can say
        "not reflected" rather than render a confident zero.
        """
        r = await self._redis()
        try:
            h = await r.hgetall("pipeline:finalizer")
        except Exception:
            return None
        if not h:
            return None

        def _i(key):
            try:
                return int(h.get(key) or 0)
            except (TypeError, ValueError):
                return 0

        now_ms = time.time() * 1000
        at = _i("at")
        age_s = round((now_ms - at) / 1000, 1) if at else None
        landing = _i("landing_blobs")
        queued = _i("queue_jobs") + _i("queue_live")
        out = {
            "landing": landing,
            "landing_age_s": (round((now_ms - _i("landing_at")) / 1000, 1)
                              if _i("landing_at") else None),
            "queue_jobs": _i("queue_jobs"),
            "queue_live": _i("queue_live"),
            "queued": queued,
            "recovery": _i("recovery_blobs"),
            "quarantine": _i("quarantine"),
            "age_s": age_s,
            # Sources landed but never finalized. raw-recovery holds one verified
            # copy per finalized source, so the gap is the true unprocessed depth
            # — far larger than the queue, which is only what has been enqueued.
            "unfinalized": max(0, landing - _i("recovery_blobs")),
        }
        # A reflection older than 30 min is presented as unknown rather than as
        # a current reading — the exact failure this panel exists to prevent.
        if age_s is not None and age_s > 1800:
            out["status"], out["level"] = (
                f"REFLECTION STALE — measured {int(age_s // 60)} min ago", "warn")
        elif out["unfinalized"] >= 100_000:
            out["status"], out["level"] = (
                f"LANDING BACKLOG {landing:,} zips — {out['unfinalized']:,} not finalized", "bad")
        elif out["unfinalized"] >= 20_000:
            out["status"], out["level"] = (
                f"landing backlog building — {out['unfinalized']:,} not finalized", "warn")
        else:
            out["status"], out["level"] = (
                f"landing {landing:,} zips, {out['unfinalized']:,} not finalized", "good")
        return out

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
        page says something useful even between operator reports. Keyed on group
        LAG, not XLEN/cap: a grouped stream sits pinned at its cap by design
        (acked entries persist until trim), which used to read as a permanent
        false 'validator saturated'."""
        worst = None  # (lag_s, group, stream)
        for b in backlogs:
            for g in b["groups"]:
                if g.get("lag_s") is not None and (worst is None or g["lag_s"] > worst[0]):
                    worst = (g["lag_s"], g["name"], b["stream"])
        if worst and worst[0] >= 60:
            return {"level": "warn", "text": f"{worst[1]} is {worst[0]:.0f}s behind on {worst[2]} — consumer falling behind. Check its replicas vs max."}
        for b in backlogs:
            for g in b["groups"]:
                if g["name"] == "archiver" and g["pending"] > 50_000:
                    return {"level": "warn", "text": "Archiver pending very high — likely an ack leak. Check the archiver."}
        if worst and worst[0] >= 15:
            return {"level": "watch", "text": f"{worst[1]} is {worst[0]:.0f}s behind on {worst[2]} — watch for backup."}
        for b in backlogs:
            if b.get("buffer") or b["groups"]:
                continue  # grouped/buffer streams pin at cap by design — lag covers them
            if b["cap"] and (b["pct"] or 0) >= 80:
                return {"level": "watch", "text": f"{b['stream']} at {b['pct']}% of cap — watch for downstream backup."}
        return {"level": "ok", "text": "All pipeline streams nominal."}

    async def close(self) -> None:
        for c in (self._client, self._raw):
            if c is not None:
                try:
                    await c.aclose()
                except Exception:
                    pass
