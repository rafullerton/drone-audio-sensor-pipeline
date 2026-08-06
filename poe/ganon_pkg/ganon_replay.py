#!/usr/bin/env python3
"""
ganon_replay.py — replay archived audio for a device/window through GANON.

Pulls hourly FLAC blobs from the Azure audio archive (located via the
`audio_catalog` Cosmos index), decodes them to 8 kHz WAV, and runs the warm
in-process GanonDetector over each hour — emitting every GANON decision. No
local cache: each run pulls fresh; the only thing bounding archive load is a
pre-flight WARNING (it lists tiers for free, no rehydration) plus how many runs
you do.

Archive-tier blobs can't be read in place, so they are rehydrated by
`Set Blob Tier -> Cool` (Standard by default, `--priority high` for ~<1 h at ~5x
cost) and processed on a later pass (`--process-pending`). Recent windows
(Hot/Cool) process immediately.

Default = GANON-direct sweep. `--pipeline` is a scaffold that would instead
inject the 8 kHz audio into the live ingest stream as device GANON-TEST-SENSOR.

Auth: DefaultAzureCredential (managed identity in-cluster, or `az login` locally
with Cosmos data-plane + Storage Blob Data RBAC). Detection science is identical
to the CLI; GANON_MATCH_DTYPE=float64 reproduces original numerics.

Env / flags:
  CATALOG_COSMOS_ENDPOINT, CATALOG_COSMOS_DATABASE=drone, CATALOG_COSMOS_CONTAINER=audio_catalog
  BLOB_ACCOUNT_URL, BLOB_CONTAINER=audio
  GANON_DETECTION_CONFIG, GANON_TEMPLATE_BANK, GANON_CONFIG, GANON_MODULE_ROOT=.

Examples:
  ganon_replay.py --device ARGOS-SHAW-SH006 --start 2026-05-01T00:00Z --hours 24 --out ./out
  ganon_replay.py --random --hours 24 --out ./out --yes
  ganon_replay.py --device ... --start ... --hours 24 --out ./out --process-pending
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

# --- rough cost rates ($/GB); US-Gov runs somewhat higher, treat as estimates ---
RATE_ARCHIVE_RETRIEVE_STD = 0.022
RATE_ARCHIVE_RETRIEVE_HIGH = 0.10
RATE_ARCHIVE_EARLY_DELETE_MAX = 0.006   # moving out of Archive <180 days, prorated max
RATE_COOL_READ = 0.01
TARGET_FS = 8000


def _env(k, d=None):
    return os.environ.get(k, d)


# Replay deterministically uses the RandomForest config unless one is named
# explicitly (--detection-config / GANON_DETECTION_CONFIG) -- a stale shell env
# pointing at the HGB cascade config silently made every candidate ~2x pricier.
_DEFAULT_DETECTION_CONFIG = str(Path(__file__).resolve().parent / "drone_8.2WAV.json")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--device", help="device_id to replay (catalog partition key)")
    g.add_argument("--random", action="store_true", help="pick a random device + past 24h window from the catalog")
    p.add_argument("--start", help="window start, UTC ISO (e.g. 2026-05-01T00:00Z); required with --device")
    p.add_argument("--hours", type=float, default=24.0)
    p.add_argument("--out", default="./replay_out", help="dir for the 8 kHz WAVs + decision JSONL")
    p.add_argument("--priority", choices=["standard", "high"], default="standard",
                   help="archive rehydration priority (standard ~<=15h cheap; high ~<1h ~5x)")
    p.add_argument("--process-pending", action="store_true",
                   help="second pass: process blobs whose rehydration has since completed")
    p.add_argument("--pipeline", action="store_true", help="(scaffold) inject as GANON-TEST-SENSOR instead of direct GANON")
    p.add_argument("--yes", action="store_true", help="skip the cost/volume confirmation prompt")
    # config (env defaults)
    p.add_argument("--catalog-endpoint", default=_env("CATALOG_COSMOS_ENDPOINT"))
    p.add_argument("--catalog-database", default=_env("CATALOG_COSMOS_DATABASE", "drone"))
    p.add_argument("--catalog-container", default=_env("CATALOG_COSMOS_CONTAINER", "audio_catalog"))
    p.add_argument("--blob-account-url", default=_env("BLOB_ACCOUNT_URL"))
    p.add_argument("--blob-connection-string", default=_env("BLOB_CONNECTION_STRING"),
                   help="shared-key conn string for blob (else DefaultAzureCredential). "
                        "Matches the archiver's auth; use when you lack Storage Blob Data RBAC.")
    p.add_argument("--blob-container", default=_env("BLOB_CONTAINER", "audio"))
    p.add_argument("--detection-config", default=_env("GANON_DETECTION_CONFIG", _DEFAULT_DETECTION_CONFIG),
                   help="detection config JSON; defaults to the RandomForest config next to this "
                        "script (the HGB cascade is opt-in via flag or GANON_DETECTION_CONFIG)")
    p.add_argument("--template-bank", default=_env("GANON_TEMPLATE_BANK"))
    p.add_argument("--config", default=_env("GANON_CONFIG"))
    p.add_argument("--module-root", default=_env("GANON_MODULE_ROOT", "."))
    return p.parse_args(argv)


def _hourkey(dt):
    return dt.strftime("%Y%m%d%H")


def _blob_name(blob_path, container):
    """Catalog `blob_path` is '<container>/<name>' (archiver write_hour returns
    container+'/'+name); the Blob SDK wants the name relative to the container."""
    pre = container + "/"
    return blob_path[len(pre):] if blob_path.startswith(pre) else blob_path


def resolve_window(args, catalog):
    """Return (device_id, [catalog docs]) for the requested window."""
    if args.random:
        devs = [r["device_id"] for r in catalog.query_items(
            "SELECT DISTINCT VALUE c.device_id FROM c", enable_cross_partition_query=True)]
        if not devs:
            raise SystemExit("catalog is empty")
        dev = random.choice(devs)
        keys = sorted(r["hour_key"] for r in catalog.query_items(
            "SELECT VALUE c.hour_key FROM c WHERE c.device_id=@d",
            parameters=[{"name": "@d", "value": dev}], partition_key=dev))
        if not keys:
            raise SystemExit(f"no audio for {dev}")
        start = datetime.strptime(random.choice(keys)[:8], "%Y%m%d").replace(tzinfo=timezone.utc)
    else:
        if not args.start:
            raise SystemExit("--start is required with --device")
        dev = args.device
        start = datetime.fromisoformat(args.start.replace("Z", "+00:00")).astimezone(timezone.utc)
    end = start + timedelta(hours=args.hours)
    # hour_key is "YYYYMMDDHH" for live (hourly) blobs but "YYYYMMDD" for backfilled
    # (daily) blobs. Query at DAY granularity to catch BOTH, then keep: a daily blob
    # whose day overlaps the window, or an hourly blob whose hour is inside it.
    lo_day = start.strftime("%Y%m%d")
    hi_day_excl = ((end - timedelta(microseconds=1)).date() + timedelta(days=1)).strftime("%Y%m%d")
    raw = list(catalog.query_items(
        "SELECT c.blob_path, c.sample_rate, c.size_bytes, c.origin, c.hour_key, c.first_captured_ms "
        "FROM c WHERE c.device_id=@d AND c.hour_key>=@lo AND c.hour_key<@hi ORDER BY c.hour_key",
        parameters=[{"name": "@d", "value": dev}, {"name": "@lo", "value": lo_day}, {"name": "@hi", "value": hi_day_excl}],
        partition_key=dev))
    lo_h, hi_h = start.strftime("%Y%m%d%H"), end.strftime("%Y%m%d%H")
    docs = [r for r in raw
            if len(str(r["hour_key"])) <= 8            # daily blob: spans its whole day
            or lo_h <= str(r["hour_key"]) < hi_h]      # hourly blob: must be in the window
    return dev, start, end, docs


def blob_tier(bc):
    """(tier, is_archive, is_rehydrating) from blob properties — no rehydration, free."""
    pr = bc.get_blob_properties()
    tier = (pr.blob_tier or "").lower()
    rehydrating = bool(getattr(pr, "archive_status", None))
    return tier, tier == "archive", rehydrating


def preflight(docs, container_client, priority):
    """List tiers (free) and print the cost/volume WARNING. Returns (online, archive) doc lists."""
    online, archive, total_gb, arch_gb = [], [], 0.0, 0.0
    for d in docs:
        bc = container_client.get_blob_client(_blob_name(d["blob_path"], container_client.container_name))
        try:
            tier, is_arch, rehydrating = blob_tier(bc)
        except Exception as e:
            print(f"  [skip] {d['blob_path']}: {e}", flush=True)
            continue
        gb = (d.get("size_bytes") or 0) / 1e9
        total_gb += gb
        if is_arch and not rehydrating:
            archive.append(d); arch_gb += gb
        else:
            online.append(d)
    rate = RATE_ARCHIVE_RETRIEVE_HIGH if priority == "high" else RATE_ARCHIVE_RETRIEVE_STD
    est = arch_gb * (rate + RATE_ARCHIVE_EARLY_DELETE_MAX)
    print("\n" + "=" * 64)
    print(f"  PRE-FLIGHT: {len(docs)} hourly blobs, {total_gb:.2f} GB total")
    print(f"  online (Hot/Cool, instant): {len(online)} blobs")
    print(f"  ARCHIVE (need rehydrate):   {len(archive)} blobs, {arch_gb:.2f} GB")
    if archive:
        eta = "~<1 h" if priority == "high" else "~up to 15 h"
        print(f"  >>> WARNING: rehydrating {arch_gb:.2f} GB at '{priority}' ~= ${est:.2f} "
              f"(retrieval+early-delete), latency {eta}.")
        print(f"  >>> No cache: re-running re-reads. Set Blob Tier -> Cool (lifecycle re-archives later).")
    print("=" * 64 + "\n")
    return online, archive


def rehydrate(archive_docs, container_client, priority):
    from azure.storage.blob import StandardBlobTier, RehydratePriority
    pr = RehydratePriority.High if priority == "high" else RehydratePriority.Standard
    n = 0
    for d in archive_docs:
        try:
            container_client.get_blob_client(_blob_name(d["blob_path"], container_client.container_name)).set_standard_blob_tier(
                StandardBlobTier.Cool, rehydrate_priority=pr)
            n += 1
        except Exception as e:
            print(f"  [rehydrate fail] {d['blob_path']}: {e}", flush=True)
    return n


def process(online_docs, container_client, detector, out_dir, decisions_fp, device):
    """Download -> decode to 8 kHz WAV -> GANON -> emit decisions. Returns (#blobs, #fires)."""
    from flac_source import decode_flac_bytes
    import soundfile as sf
    import contextlib, io
    blobs = fires = 0
    for d in online_docs:
        bp = d["blob_path"]
        try:
            raw = container_client.get_blob_client(_blob_name(bp, container_client.container_name)).download_blob().readall()
            signal, fs = decode_flac_bytes(raw, target_fs=TARGET_FS)
        except Exception as e:
            print(f"  [read fail] {bp}: {e}", flush=True); continue
        wav = Path(out_dir) / (bp.translate({ord(c): "_" for c in "/\\?#"}) + f".{TARGET_FS}.wav")
        sf.write(str(wav), signal, TARGET_FS, subtype="PCM_16")
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            res = detector.detect(signal, TARGET_FS, station=device, network=d.get("origin", ""),
                                  start_time=None, duration=len(signal) / TARGET_FS, verbose=True)
        blobs += 1
        fcms = d.get("first_captured_ms")
        for cand in res["candidates"]:
            fires += 1
            det_ms = int(fcms) + int(cand.start_seconds * 1000) if fcms not in (None, "") else None
            det_utc = (datetime.fromtimestamp(det_ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                       + f".{det_ms % 1000:03d}Z") if det_ms else None
            row = {
                "device": device,
                "detection_utc": det_utc,                    # absolute time of the hit
                "detection_ms": det_ms,
                "hour_key": d.get("hour_key"),
                "chunk_idx": cand.chunk_idx,
                "start_s": round(cand.start_seconds, 3),     # offset within the hour
                "end_s": round(cand.end_seconds, 3),
                "duration_s": round(cand.end_seconds - cand.start_seconds, 3),
                "correlation": round(cand.correlation, 4),   # template-match correlation
                "prob_tp": cand.prob_tp,                     # RandomForest P(true positive)
                "min_freq_hz": round(cand.min_freq, 1),
                "max_freq_hz": round(cand.max_freq, 1),
                "bandwidth_hz": round(cand.max_freq - cand.min_freq, 1),
                "platform": cand.platform,
                "station": cand.station, "network": cand.network, "channel": cand.channel,
                # full GANON feature bundle (harmonic + band-energy features feeding prob_tp)
                "features": {k: round(float(v), 5) for k, v in (cand.features or {}).items()},
                "blob": bp,
            }
            decisions_fp.write(json.dumps(row) + "\n")
            print(f"  FIRE {det_utc or bp+'+%.1fs' % cand.start_seconds}  corr={cand.correlation:.3f} "
                  f"prob_tp={cand.prob_tp}  {cand.min_freq:.0f}-{cand.max_freq:.0f}Hz  chunk={cand.chunk_idx}",
                  flush=True)
        # full GANON decision trace (accept/reject/harmonic/filter) for "max output"
        (Path(out_dir) / "ganon_trace.log").open("a").write(f"\n# {bp}\n" + log.getvalue())
        print(f"  {bp}: {len(res['candidates'])} fire(s) (max corr {res['correlation']:.3f})", flush=True)
    return blobs, fires


def main(argv=None):
    args = parse_args(argv)
    if args.pipeline:
        raise SystemExit("--pipeline is a scaffold; not wired yet. Run the default GANON-direct sweep.")
    from azure.cosmos import CosmosClient
    from azure.storage.blob import BlobServiceClient
    from azure.identity import DefaultAzureCredential
    from ganon_cli_v4 import GanonDetector

    cred = DefaultAzureCredential()
    catalog = (CosmosClient(args.catalog_endpoint, credential=cred)
               .get_database_client(args.catalog_database)
               .get_container_client(args.catalog_container))
    if args.blob_connection_string:
        bsc = BlobServiceClient.from_connection_string(args.blob_connection_string)
    else:
        bsc = BlobServiceClient(args.blob_account_url, credential=cred)
    container_client = bsc.get_container_client(args.blob_container)

    device, start, end, docs = resolve_window(args, catalog)
    print(f"replay device={device} window={start:%Y-%m-%dT%H:%MZ}..{end:%Y-%m-%dT%H:%MZ} "
          f"-> {len(docs)} hourly blobs", flush=True)
    if not docs:
        raise SystemExit("no archived audio for that device/window")

    online, archive = preflight(docs, container_client, args.priority)

    if args.process_pending:
        # treat everything currently online (incl. now-rehydrated) as processable
        online = [d for d in docs if d not in archive] or online
    elif archive and not args.yes:
        if input(f"Proceed? rehydrate {len(archive)} archive blobs + process {len(online)} now [y/N] ").strip().lower() != "y":
            raise SystemExit("aborted")

    Path(args.out).mkdir(parents=True, exist_ok=True)
    print(f"detection config: {args.detection_config}", flush=True)
    det = GanonDetector(config=args.config, detection_config=args.detection_config,
                        template_bank=args.template_bank, module_root=args.module_root)
    # Replay wants EVERY hit in a blob (the prod config stops at the first summary,
    # which would report only one detection for a whole-day blob).
    det._det_cfg["stop_after_first_summary_json"] = False

    t0 = time.perf_counter()
    with (Path(args.out) / "decisions.jsonl").open("a") as fp:
        nb, nf = process(online, container_client, det, args.out, fp, device)
    print(f"\nprocessed {nb} blobs, {nf} GANON fire(s) in {time.perf_counter()-t0:.0f}s "
          f"-> {args.out}/decisions.jsonl", flush=True)

    if archive and not args.process_pending:
        n = rehydrate(archive, container_client, args.priority)
        print(f"requested rehydration of {n} archive blobs ({args.priority}). "
              f"Re-run with --process-pending once they're online to finish the window.", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
