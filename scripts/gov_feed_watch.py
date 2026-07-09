#!/usr/bin/env python3
"""Gov-feed watcher — NEW STATIONS + PERFORMANCE (refocused 2026-07-08 after the
feed went live: HNL01/Honolulu + SH006/SH009/SH010/SH013/Shaw streaming).

Checks:
  1. inbound blob container — waiting zips (backlog > BACKLOG_MAX ⇒ the serial
     poller is falling behind = PERF), quarantined failed/ zips (receiver
     couldn't process = QUARANTINED), and station tokens in blob names
  2. Cosmos audio_catalog — newly archived gov hours (activity + station names)
  3. Redis cache metrics (Azure Monitor) — serverLoad / used-memory / evictions
     against the stress-test walls (sustained >70% load or memory, ANY eviction
     = silent data loss on allkeys-lru) = PERF
  4. storage PUT ops — sender upload volume (activity signal only)

Station registry lives in the state file; any device/station not seen before is
tagged NEW-STATION and remembered.

Output, first line: "IDLE ..." or "NEW-ACTIVITY: <findings>" where findings may
contain the tags NEW-STATION / PERF / QUARANTINED (the cron routes notifications
on those tags). State in ~/.cache/gov_feed_watch.json.

Run:  ingest/.venv/bin/python scripts/gov_feed_watch.py
Auth: the logged-in az CLI (blob key lookup + metrics + AzureCliCredential Cosmos).
"""
import datetime as dt
import json
import os
import re
import subprocess

ACCOUNT = "govinboundmchmr"
CONTAINER = "inbound"
SUB = "/subscriptions/90801063-ff19-42e4-ac07-e840b1368264/resourceGroups/BattleLabAFTAC/providers"
SA_ID = f"{SUB}/Microsoft.Storage/storageAccounts/{ACCOUNT}"
REDIS_ID = f"{SUB}/Microsoft.Cache/Redis/drone-audio-redis-mchmr"
COSMOS = "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/"
BASELINE_HOUR = "2026070221"
KNOWN_STATIONS = {"HNL01", "SH006", "SH009", "SH010", "SH013"}  # seed; state extends
STATE = os.path.expanduser("~/.cache/gov_feed_watch.json")

BACKLOG_MAX = 25          # waiting zips beyond this = poller falling behind
REDIS_LOAD_MAX = 70.0     # % serverLoad (stress-test scale trigger)
REDIS_MEM_MAX = 70.0      # % used memory (allkeys-lru eviction danger zone)
_STATION_RE = re.compile(r"^[A-Z]{2,5}\d{1,4}$")


def _az(*args):
    r = subprocess.run(["az", *args, "-o", "json"], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"az {args[0]} {args[1]}: {r.stderr.strip()[:300]}")
    return json.loads(r.stdout) if r.stdout.strip() else None


def load_state():
    try:
        with open(STATE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    st.setdefault("max_hour_key", BASELINE_HOUR)
    st["known_stations"] = sorted(set(st.get("known_stations") or []) | KNOWN_STATIONS)
    return st


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w") as f:
        json.dump(st, f)


def stations_from_blob_names(names):
    """Blob names look like SH.SH009.Scell.20260708_224300.zip — pull the
    station-shaped dotted token(s)."""
    found = set()
    for n in names:
        for tok in os.path.basename(n).split("."):
            if _STATION_RE.match(tok) and not tok.isdigit():
                found.add(tok)
    return found


def check_blobs():
    blobs = [b["name"] for b in (_az("storage", "blob", "list", "--account-name", ACCOUNT,
                                     "-c", CONTAINER, "--auth-mode", "key",
                                     "--num-results", "200") or [])]
    return ([b for b in blobs if not b.startswith("failed/")],
            [b for b in blobs if b.startswith("failed/")])


def check_put_ops():
    out = _az("monitor", "metrics", "list", "--resource", SA_ID + "/blobServices/default",
              "--metric", "Transactions", "--filter", "ApiName eq '*'",
              "--interval", "PT15M", "--offset", "1h15m")
    total = 0
    for series in (out or {}).get("value", [{}])[0].get("timeseries", []):
        api = (series.get("metadatavalues") or [{}])[0].get("value") or ""
        if api.lower().startswith("put"):
            total += int(sum(d.get("total") or 0 for d in series.get("data", [])))
    return total


def check_redis_perf(state):
    """Cache health vs the stress-test walls. Returns (snapshot_str, alerts).
    Memory/load alerts are DEDUPED via state: re-alert only when the value
    worsens by >=5 points over the last alerted level (or after recovering
    below the threshold). Evictions always alert — that's active data loss."""
    out = _az("monitor", "metrics", "list", "--resource", REDIS_ID,
              "--metric", "serverLoad,usedmemorypercentage,evictedkeys,operationsPerSecond",
              "--interval", "PT15M", "--offset", "30m")
    vals = {}
    for v in (out or {}).get("value", []):
        name = v["name"]["value"]
        pts = [(p.get("maximum") if p.get("maximum") is not None else p.get("total"))
               for p in (v.get("timeseries") or [{}])[0].get("data", [])]
        pts = [p for p in pts if p is not None]
        vals[name] = max(pts) if pts else None
    load = vals.get("serverLoad")
    mem = vals.get("usedmemorypercentage")
    evic = vals.get("evictedkeys")
    ops = vals.get("operationsPerSecond")
    snap = (f"redis load={load if load is not None else '?'}% "
            f"mem={mem if mem is not None else '?'}% ops={ops if ops is not None else '?'}/s "
            f"evictions={int(evic) if evic is not None else '?'}")
    alerts = []
    if evic:
        alerts.append(f"PERF: Redis EVICTING keys ({int(evic)} in 30m) — allkeys-lru is "
                      "silently dropping data; raise memory or cut stream caps NOW")
    if mem is not None and mem > REDIS_MEM_MAX:
        if mem >= (state.get("mem_alerted") or 0) + 5:
            alerts.append(f"PERF: Redis memory {mem:.0f}% (> {REDIS_MEM_MAX:.0f}% danger zone)")
            state["mem_alerted"] = mem
    else:
        state["mem_alerted"] = 0
    if load is not None and load > REDIS_LOAD_MAX:
        if load >= (state.get("load_alerted") or 0) + 5:
            alerts.append(f"PERF: Redis serverLoad {load:.0f}% (> {REDIS_LOAD_MAX:.0f}% scale trigger — "
                          "C1→P1 decision point, see docs/STRESS_TEST_1K.md)")
            state["load_alerted"] = load
    else:
        state["load_alerted"] = 0
    return snap, alerts


def rescue_overwrites(state):
    """STOPGAP for the archiver flush-overwrite bug (2026-07-09): a mid-hour
    archiver restart (Redis connection drop) or late-arriving bursts re-flush an
    hour bucket and REPLACE its blob+manifest. Soft delete (1-day) keeps each
    replaced version as a soft-deleted snapshot — this undeletes them and copies
    every not-yet-rescued version to recovery/<name>.<snapshot-ts>, so nothing
    can age out before the archiver fix lands. Idempotent via state['rescued']."""
    from azure.storage.blob import ContainerClient
    key_out = subprocess.run(
        ["az", "storage", "account", "keys", "list", "-g", "BattleLabAFTAC",
         "-n", "droneaudioarchmchmr", "--query", "[0].value", "-o", "tsv"],
        capture_output=True, text=True, timeout=60)
    key = key_out.stdout.strip()
    if not key:
        raise RuntimeError("no storage key")
    acct = "https://droneaudioarchmchmr.blob.core.usgovcloudapi.net"
    cc = ContainerClient(account_url=acct, container_name="audio", credential=key)
    rescued = set(state.get("rescued") or [])
    new = []
    for prefix in ("prod/", "manifests/prod/"):
        pending_undelete = set()
        snaps = []
        for b in cc.list_blobs(name_starts_with=prefix, include=["snapshots", "deleted"]):
            if b.snapshot:
                dest = f"recovery/{b.name}.{b.snapshot.replace(':', '').replace('.', '_')}"
                if dest not in rescued:
                    snaps.append((b.name, b.snapshot, dest))
                    if b.deleted:
                        pending_undelete.add(b.name)
        for name in pending_undelete:
            cc.get_blob_client(name).undelete_blob()
        for name, snap, dest in snaps:
            cc.get_blob_client(dest).start_copy_from_url(f"{acct}/audio/{name}?snapshot={snap}")
            new.append(dest)
    state["rescued"] = sorted(rescued | set(new))
    return new


def check_catalog(since_hour):
    from azure.cosmos import CosmosClient          # deferred: needs ingest/.venv
    from azure.identity import AzureCliCredential
    cat = (CosmosClient(COSMOS, credential=AzureCliCredential())
           .get_database_client("drone").get_container_client("audio_catalog"))
    q = ("SELECT c.device_id, c.site, c.hour_key, c.burst_count, c.duration_s FROM c "
         "WHERE (STARTSWITH(c.device_id,'HNL') OR STARTSWITH(c.device_id,'GOV') "
         "OR STARTSWITH(c.device_id,'SH')) AND c.hour_key > @h")
    return sorted(cat.query_items(q, parameters=[{"name": "@h", "value": since_hour}],
                                  enable_cross_partition_query=True),
                  key=lambda r: r["hour_key"])


def main():
    st = load_state()
    known = set(st["known_stations"])
    findings, new_stations = [], set()

    try:
        waiting, failed = check_blobs()
        if failed:
            findings.append(f"QUARANTINED: {len(failed)} zip(s) under failed/ "
                            f"(receiver could not process): {', '.join(failed[:5])}")
        if len(waiting) > BACKLOG_MAX:
            findings.append(f"PERF: {len(waiting)} zips backlogged in inbound — the serial "
                            f"poller is falling behind the sender")
        new_stations |= stations_from_blob_names(waiting) - known
    except Exception as e:
        print(f"warn: blob check failed: {e}")

    try:
        snap, perf_alerts = check_redis_perf(st)
        findings.extend(perf_alerts)
    except Exception as e:
        snap = "redis metrics unavailable"
        print(f"warn: redis check failed: {e}")

    puts = None
    try:
        puts = check_put_ops()
    except Exception as e:
        print(f"warn: put-ops check failed: {e}")

    try:
        rows = check_catalog(st["max_hour_key"])
        if rows:
            st["max_hour_key"] = max(r["hour_key"] for r in rows)
            new_stations |= {r["device_id"] for r in rows} - known
            by_dev = {}
            for r in rows:
                d = by_dev.setdefault(r["device_id"], {"hours": 0, "bursts": 0, "site": r.get("site")})
                d["hours"] += 1
                d["bursts"] += int(r.get("burst_count") or 0)
            findings.append("archived: " + "; ".join(
                f"{dev} ({v['site']}) {v['hours']}h/{v['bursts']} bursts"
                for dev, v in sorted(by_dev.items())))
    except Exception as e:
        print(f"warn: catalog check failed: {e}")

    try:
        rescued = rescue_overwrites(st)
        if rescued:
            findings.append(f"OVERWRITE: archiver replaced {len(rescued)} archive blob "
                            f"version(s) since last tick — rescued to recovery/ "
                            f"(flush-overwrite bug, fix pending)")
    except Exception as e:
        print(f"warn: overwrite-rescue failed: {e}")

    if new_stations:
        findings.insert(0, "NEW-STATION: " + ", ".join(sorted(new_stations))
                        + " (grep receiver logs for site/ring)")
        st["known_stations"] = sorted(known | new_stations)

    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    flow = f"uploads(75m)={puts}" if puts is not None else "uploads(75m)=?"
    save_state(st)
    if findings:
        print(f"NEW-ACTIVITY: {' | '.join(findings)} [{flow}; {snap}]")
    else:
        print(f"IDLE (checked {now}; {flow}; {snap}; stations known: {len(known)})")


if __name__ == "__main__":
    main()
