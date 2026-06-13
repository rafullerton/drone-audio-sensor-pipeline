#!/usr/bin/env python3
"""Backfill the Argos Shaw sensors' audio archive from QST for the past week.

WHY: the pre-fix odd-byte bug (see shaw_bridge/qst.py) silently dropped ~half
of every active station's QST pulls for as long as the bridge ran, so the
archived hours are full of gaps. QST is the source of truth and has continuous
audio, so this reconstructs the missing hours straight from it.

WHAT IT DOES, per station x clock-hour in the window:
  - If the Cosmos catalog says the hour is already near-complete
    (burst_count >= BACKFILL_MIN_BURSTS), skip it.
  - Otherwise pull the FULL hour from QST (in sub-windows), chunk into 5 s
    bursts, and write a complete hourly FLAC + manifest + catalog doc that is
    byte-identical in FORMAT to the live archiver (reuses archiver.packager /
    blobstore / catalog).

It writes DIRECTLY to the archive (blob + catalog) and does NOT POST through
ingest. That is deliberate:
  - no flood of a week of retroactive detector/validator candidates, and
  - re-pulling each gappy hour COMPLETE means the rewrite can't clobber a
    previously-archived hour with a partial (the archiver builds an hour's blob
    from whatever bursts it holds; a partial gap-fill through ingest would
    overwrite the hour with only the gap audio).

It does NOT run detection over the backfilled audio — it fills the audio
record / Availability, not the detections store. (Re-running detection over a
week is a separate, much heavier job.)

Run quietly in the background (the launcher below sets the keys):
  nohup .venv-backfill/bin/python scripts/backfill_shaw.py > /tmp/backfill_shaw.log 2>&1 &

Env knobs (all optional):
  BACKFILL_DAYS=7              how far back (clock hours, excludes current hour)
  BACKFILL_STATIONS=SH002,...  limit to these short ids (default: all live SH)
  BACKFILL_MIN_BURSTS=700      skip an hour whose catalog burst_count >= this
  BACKFILL_SUBWINDOW_S=600     QST pull chunk size (bounds intra-hour misalign)
  BACKFILL_PACE_S=0.5          sleep between hours (be kind to QST/storage)
  BACKFILL_DRYRUN=1            pull + package + log, but write nothing
Creds (set by the launcher, NOT committed):
  QST_* (or ../yamnet-drone-detector/.env), ARCHIVER_BLOB_CONNECTION_STRING,
  COSMOS_KEY (Cosmos master key for the catalog account).
"""
from __future__ import annotations

import datetime
import io
import json
import logging
import os
import sys
import time
from datetime import timedelta, timezone

import numpy as np
import soundfile as sf

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "shaw_bridge", "src"))
sys.path.insert(0, os.path.join(ROOT, "archiver", "src"))

from shaw_bridge.locations import STATIONS, device_id_for, location_for  # noqa: E402
from shaw_bridge.qst import QstClient  # noqa: E402
from archiver.blobstore import BlobStore  # noqa: E402
from archiver.catalog import AudioCatalog  # noqa: E402
from archiver.config import Config  # noqa: E402
from archiver.packager import Burst, HourBucket, package  # noqa: E402

log = logging.getLogger("backfill")
BURST_S = 5
ORIGIN = "argos"  # Shaw fleet -> prod/ prefix, prod TTL (matches the live bridge)


def _load_env_file(path: str) -> dict:
    d: dict = {}
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                d[k] = v
    return d


def _make_qst() -> QstClient:
    env = _load_env_file(os.path.join(ROOT, "..", "yamnet-drone-detector", ".env"))
    g = lambda k: os.environ.get(k) or env.get(k)  # noqa: E731

    class _C:
        kc_url = g("QST_KC_URL")
        realm = g("QST_REALM")
        client_id = g("QST_CLIENT_ID")
        client_secret = g("QST_CLIENT_SECRET")
        api_base = g("QST_API_BASE")
        channel = os.environ.get("QST_CHANNEL", "Scell")

    return QstClient(_C())


def _make_catalog(cfg: Config):
    """AudioCatalog wired with the Cosmos MASTER KEY (this script runs off a
    laptop whose user lacks the managed identity's Cosmos data-plane role)."""
    cat = AudioCatalog(cfg)
    key = os.environ.get("COSMOS_KEY")
    if not (cfg.catalog.enabled and cfg.catalog.endpoint and key):
        log.warning("catalog DISABLED (no COSMOS_KEY/endpoint) — blobs still written, index will lag")
        return cat
    from azure.cosmos import CosmosClient

    cat._client = CosmosClient(cfg.catalog.endpoint, credential=key)
    db = cat._client.get_database_client(cfg.catalog.database)
    cat._container = db.get_container_client(cfg.catalog.container)
    cat._detections = db.get_container_client(cfg.catalog.detections_container)
    cat._active = True
    return cat


def _existing_burst_count(cat: AudioCatalog, device_id: str, blob_path: str):
    """Catalog burst_count for an hour, or None if not indexed/unknown."""
    if not getattr(cat, "_active", False):
        return None
    doc_id = blob_path.translate({ord(c): "_" for c in "/\\?#"})
    try:
        doc = cat._container.read_item(item=doc_id, partition_key=device_id)
        return int(doc.get("burst_count") or 0)
    except Exception:
        return None


def _pull_hour(qst: QstClient, short_id: str, device_id: str, site: str,
               hour_start: datetime.datetime, subwin_s: int) -> HourBucket:
    """Pull a full clock hour from QST into a HourBucket of 5 s FLAC bursts.
    Bursts are labelled captured_ms = sub-window start + i*5s, so any intra-hour
    QST gap only misaligns within one sub-window."""
    bucket = HourBucket(
        device_id=device_id, origin=ORIGIN,
        hour_key=hour_start.strftime("%Y/%m/%d/%H"), opened_monotonic=time.monotonic(),
    )
    seq = 0
    hour_end = hour_start + timedelta(hours=1)
    t = hour_start
    while t < hour_end:
        wend = min(t + timedelta(seconds=subwin_s), hour_end)
        pcm, sr = qst.fetch_audio(short_id, t, wend)
        sr = sr or 8000
        burst_n = BURST_S * sr
        if len(pcm) >= burst_n:
            for i in range(len(pcm) // burst_n):
                chunk = pcm[i * burst_n:(i + 1) * burst_n]
                buf = io.BytesIO()
                sf.write(buf, chunk, sr, format="FLAC", subtype="PCM_16")
                cap_ms = int((t.timestamp() + i * BURST_S) * 1000)
                seq += 1
                bucket.add(Burst(
                    device_id=device_id, origin=ORIGIN, seq=seq, captured_ms=cap_ms,
                    sample_rate=sr, site=site, flac=buf.getvalue(),
                ))
        t = wend
    return bucket


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    for noisy in ("azure", "azure.core.pipeline.policies.http_logging_policy", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    days = int(os.environ.get("BACKFILL_DAYS", "7"))
    min_bursts = int(os.environ.get("BACKFILL_MIN_BURSTS", "700"))
    subwin = int(os.environ.get("BACKFILL_SUBWINDOW_S", "600"))
    pace = float(os.environ.get("BACKFILL_PACE_S", "0.5"))
    dryrun = os.environ.get("BACKFILL_DRYRUN", "") not in ("", "0", "false", "False")
    only = [s.strip().upper() for s in os.environ.get("BACKFILL_STATIONS", "").split(",") if s.strip()]

    qst = _make_qst()
    qst.token()
    qst.source_id()
    cfg = Config()
    blob = BlobStore(cfg)
    blob.connect()
    cat = _make_catalog(cfg)

    short_ids = sorted(STATIONS.keys())
    if only:
        short_ids = [s for s in short_ids if s in only]

    max_hours = int(os.environ.get("BACKFILL_MAX_HOURS", "0"))  # 0 = no cap
    now = datetime.datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    hours = sorted(now - timedelta(hours=h) for h in range(1, days * 24 + 1))  # oldest -> newest
    if max_hours > 0:
        hours = hours[-max_hours:]  # most-recent N hours (for a bounded/test run)

    # Liveness probe: skip stations QST has no audio for (the offline SH0xx).
    live = []
    for sid in short_ids:
        ok = False
        for probe in (now - timedelta(hours=2), now - timedelta(hours=int(days * 24 / 2))):
            try:
                pcm, _ = qst.fetch_audio(sid, probe, probe + timedelta(seconds=120))
                if len(pcm) > 0:
                    ok = True
                    break
            except Exception:
                pass
        (live.append(sid) if ok else log.info("skip %s — no QST audio", sid))
    log.info("backfill window: %s .. %s (%d h); live stations (%d): %s%s",
             hours[0].strftime("%Y-%m-%d %H:%MZ"), hours[-1].strftime("%Y-%m-%d %H:%MZ"),
             len(hours), len(live), ",".join(live), "  [DRYRUN]" if dryrun else "")

    stats = {"filled": 0, "skipped": 0, "empty": 0, "errors": 0, "bursts": 0}
    for sid in live:
        device_id = device_id_for(sid)
        lat, lon, site = location_for(sid) or (0.0, 0.0, f"ARGOS - {sid}")
        for hstart in hours:
            hour_key = hstart.strftime("%Y/%m/%d/%H")
            blob_path = f"{cfg.blob.container}/{cfg.blob.prod_prefix}/{device_id}/{hour_key}.flac"
            had = _existing_burst_count(cat, device_id, blob_path)
            if had is not None and had >= min_bursts:
                stats["skipped"] += 1
                continue
            try:
                bucket = _pull_hour(qst, sid, device_id, site, hstart, subwin)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s %s] QST pull failed: %s", device_id, hour_key, e)
                stats["errors"] += 1
                continue
            if not bucket.bursts:
                stats["empty"] += 1
                continue
            if dryrun:
                log.info("[%s %s] DRYRUN would fill %d bursts (had %s)",
                         device_id, hour_key, len(bucket.bursts), had)
                stats["filled"] += 1
                stats["bursts"] += len(bucket.bursts)
                continue
            try:
                flac, manifest = package(bucket)
                bp = blob.write_hour(
                    origin=ORIGIN, device_id=device_id, hour_key=hour_key,
                    flac=flac, manifest=json.dumps(manifest).encode(), site=site,
                )
                cat.upsert(manifest, blob_path=bp, origin=ORIGIN,
                           flac_tier=blob.upload_tier_for(ORIGIN), size_bytes=len(flac))
                stats["filled"] += 1
                stats["bursts"] += len(bucket.bursts)
                log.info("[%s %s] filled %d bursts (had %s)",
                         device_id, hour_key, len(bucket.bursts), had)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s %s] write failed: %s", device_id, hour_key, e)
                stats["errors"] += 1
            time.sleep(pace)
        log.info("station %s done — running totals: %s", device_id, stats)

    blob.close()
    cat.close()
    log.info("BACKFILL COMPLETE: %s", stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
