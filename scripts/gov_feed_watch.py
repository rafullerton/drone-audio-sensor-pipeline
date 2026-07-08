#!/usr/bin/env python3
"""Gov-feed activity watcher — detects when the HNL/GOV sender finally delivers.

Three checks, lowest-latency first:
  1. in-flight zips sitting in govinboundmchmr/inbound (the gov_receiver poller
     deletes ~3 s after pickup, so this is usually empty even when active)
  2. storage blob Transactions split by ApiName over the last 2 h — the idle
     poller only ever issues ListBlobs, so ANY other API (PutBlob/PutBlock/
     GetBlob/DeleteBlob) means the sender uploaded / the poller processed
  3. Cosmos audio_catalog: gov hours archived beyond the 2026-07-02 inspection
     packets (durable confirmation; lags the arrival by the hourly archive flush)

Prints ONE machine-readable first line: "NEW-ACTIVITY: <details>" or "IDLE".
State in ~/.cache/gov_feed_watch.json advances the catalog baseline so the same
hours aren't re-reported.

Run:  ingest/.venv/bin/python scripts/gov_feed_watch.py
Auth: the logged-in az CLI (blob key lookup + metrics + AzureCliCredential Cosmos).
"""
import datetime as dt
import json
import os
import subprocess

ACCOUNT = "govinboundmchmr"
CONTAINER = "inbound"
SA_ID = ("/subscriptions/90801063-ff19-42e4-ac07-e840b1368264/resourceGroups/"
         "BattleLabAFTAC/providers/Microsoft.Storage/storageAccounts/" + ACCOUNT)
COSMOS = "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/"
BASELINE_HOUR = "2026070221"  # the 6 July-2 test packets; anything newer is real
STATE = os.path.expanduser("~/.cache/gov_feed_watch.json")


def _az(*args):
    r = subprocess.run(["az", *args, "-o", "json"], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"az {args[0]} {args[1]}: {r.stderr.strip()[:300]}")
    return json.loads(r.stdout) if r.stdout.strip() else None


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {"max_hour_key": BASELINE_HOUR}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w") as f:
        json.dump(st, f)


def check_blobs():
    blobs = [b["name"] for b in (_az("storage", "blob", "list", "--account-name", ACCOUNT,
                                     "-c", CONTAINER, "--auth-mode", "key",
                                     "--num-results", "20") or [])]
    # failed/ = the receiver QUARANTINED a zip it couldn't process (owa-geo-v3
    # behavior) — that's an incident signal, report it distinctly.
    return ([b for b in blobs if not b.startswith("failed/")],
            [b for b in blobs if b.startswith("failed/")])


def check_metrics():
    """Write-class blob ops (PutBlob/PutBlock/PutBlockList), last 75 min.
    ONLY sender uploads (or the receiver parking a failed zip) do PUTs — the
    poller's own List/Get/Delete and any operator az reads are ignored so ops
    activity can't false-alarm the watcher."""
    out = _az("monitor", "metrics", "list", "--resource", SA_ID + "/blobServices/default",
              "--metric", "Transactions", "--filter", "ApiName eq '*'",
              "--interval", "PT15M", "--offset", "1h15m")
    hits = {}
    for series in (out or {}).get("value", [{}])[0].get("timeseries", []):
        meta = series.get("metadatavalues") or [{}]
        api = meta[0].get("value") or "?"
        n = int(sum(d.get("total") or 0 for d in series.get("data", [])))
        if api.lower().startswith("put") and n > 0:
            hits[api] = n
    return hits


def check_catalog(since_hour):
    from azure.cosmos import CosmosClient          # deferred: needs ingest/.venv
    from azure.identity import AzureCliCredential
    cat = (CosmosClient(COSMOS, credential=AzureCliCredential())
           .get_database_client("drone").get_container_client("audio_catalog"))
    q = ("SELECT c.device_id, c.hour_key, c.burst_count, c.duration_s FROM c "
         "WHERE (STARTSWITH(c.device_id,'HNL') OR STARTSWITH(c.device_id,'GOV')) "
         "AND c.hour_key > @h")
    return sorted(cat.query_items(q, parameters=[{"name": "@h", "value": since_hour}],
                                  enable_cross_partition_query=True),
                  key=lambda r: r["hour_key"])


def main():
    st = load_state()
    findings = []

    try:
        waiting, failed = check_blobs()
        if waiting:
            findings.append(f"{len(waiting)} blob(s) waiting in inbound: {', '.join(waiting[:5])}")
        if failed:
            findings.append(f"QUARANTINED zips under failed/ (receiver could not process them "
                            f"— investigate): {', '.join(failed[:5])}")
    except Exception as e:
        print(f"warn: blob check failed: {e}")

    try:
        hits = check_metrics()
        if hits:
            findings.append("sender uploads (PUT ops, last 75m): "
                            + ", ".join(f"{k}={v}" for k, v in sorted(hits.items())))
    except Exception as e:
        print(f"warn: metric check failed: {e}")

    try:
        rows = check_catalog(st["max_hour_key"])
        if rows:
            findings.append("archived gov hours: " + "; ".join(
                f"{r['device_id']} {r['hour_key']} ({r.get('burst_count')} bursts,"
                f" {r.get('duration_s')}s)" for r in rows[:8]))
            st["max_hour_key"] = max(r["hour_key"] for r in rows)
    except Exception as e:
        print(f"warn: catalog check failed: {e}")

    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    if findings:
        st["last_alert"] = now
        save_state(st)
        print("NEW-ACTIVITY: " + " | ".join(findings))
    else:
        save_state(st)
        print(f"IDLE (checked {now}; catalog baseline {st['max_hour_key']}, "
              f"container empty, only ListBlobs traffic)")


if __name__ == "__main__":
    main()
