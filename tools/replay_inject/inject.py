#!/usr/bin/env python3
"""Replay archived audio through the LIVE cascade — an in-VNet burst injector.

Re-injects a past window of archived audio into the `audio_bursts` Redis stream,
one 5 s burst every 5 s (real-time), exactly as a live phone delivers — so it
flows through the full live cascade (AE detector -> persistence/suppression gate
-> GANON -> detections). Used to A/B a config change on the same real audio.

Isolation (no conflicting double-data with the original run):
  - Every source device is remapped to a SIM identity (SIM_PREFIX + device_id).
  - origin = "sim"  -> the validator writes those detections with the short sim
    TTL (~1 h), so they can't collide with or overwrite the original real-device
    detections already in Cosmos, and self-expire.
  - captured_ms is stamped at "now" + offset-into-window, so timestamps don't
    overlap the originals either. Compare by offset-into-window.

All devices with archived audio in the window (matching DEVICE_PREFIX) are
replayed CONCURRENTLY on one real-time timeline, so the whole block takes
~(window length) wall-clock regardless of device count.

Reusable: every knob is an env var; re-run for another window by starting the
Container Apps job with new REPLAY_WINDOW_START/END (see README.md).

Env:
  REDIS_URL                 target Redis (must reach audio_bursts)
  REPLAY_TARGET_STREAM      default "audio_bursts"
  REPLAY_WINDOW_START       ISO8601 UTC, e.g. 2026-07-22T16:40:00Z
  REPLAY_WINDOW_END         ISO8601 UTC, e.g. 2026-07-22T18:30:00Z
  REPLAY_DEVICE_PREFIX      only replay devices whose id starts with this (e.g. "PATRICK"); "" = all
  REPLAY_SIM_PREFIX         default "SIM-"       (remapped device id prefix)
  REPLAY_ORIGIN             default "sim"        (detection TTL bucket)
  REPLAY_SPEED              default 1.0          (wall-clock divisor; 1.0 = real-time; >1 faster, NOT faithful to the 5 s suppression TTL)
  REPLAY_BURST_S            default 5.0
  CATALOG_COSMOS_ENDPOINT / CATALOG_COSMOS_DATABASE / CATALOG_CONTAINER   audio_catalog index
  BLOB_CONTAINER            default "audio"
  BLOB_CONNECTION_STRING    OR  BLOB_ACCOUNT_URL (+ managed identity)
  REPLAY_DRY_RUN            "1" = plan only, no xadd (prints the schedule + exits)
"""
from __future__ import annotations

import datetime as dt
import io
import os
import sys
import time

import numpy as np


def _env(k, d=""):
    return os.environ.get(k, d)


def _iso_ms(s: str) -> int:
    return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)


def _hour_keys(lo_ms: int, hi_ms: int) -> list[str]:
    """YYYYMMDDHH keys covering [lo, hi], inclusive of the boundary hours."""
    keys, t = [], dt.datetime.fromtimestamp(lo_ms / 1000, dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    end = dt.datetime.fromtimestamp(hi_ms / 1000, dt.timezone.utc)
    while t <= end:
        keys.append(t.strftime("%Y%m%d%H"))
        t += dt.timedelta(hours=1)
    return keys


def catalog_docs(lo_ms, hi_ms, prefix):
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential
    c = CosmosClient(_env("CATALOG_COSMOS_ENDPOINT"), credential=DefaultAzureCredential())
    cont = (c.get_database_client(_env("CATALOG_COSMOS_DATABASE", "drone"))
             .get_container_client(_env("CATALOG_CONTAINER", "audio_catalog")))
    hks = _hour_keys(lo_ms, hi_ms)
    inlist = ",".join("'%s'" % h for h in hks)
    q = ("SELECT c.device_id, c.blob_path, c.sample_rate, c.first_captured_ms, "
         "c.last_captured_ms, c.site, c.hour_key FROM c WHERE c.hour_key IN (%s)" % inlist)
    docs = list(cont.query_items(q, enable_cross_partition_query=True))
    if prefix:
        docs = [d for d in docs if str(d.get("device_id", "")).startswith(prefix)]
    return docs


def blob_service():
    from azure.storage.blob import BlobServiceClient
    conn = _env("BLOB_CONNECTION_STRING")
    if conn:
        return BlobServiceClient.from_connection_string(conn)
    from azure.identity import DefaultAzureCredential
    return BlobServiceClient(account_url=_env("BLOB_ACCOUNT_URL"), credential=DefaultAzureCredential())


def decode_flac(blob: bytes) -> tuple[np.ndarray, int]:
    import soundfile as sf
    pcm, sr = sf.read(io.BytesIO(blob), dtype="int16")
    if pcm.ndim > 1:
        pcm = pcm[:, 0]
    return pcm, int(sr)


def encode_flac(pcm: np.ndarray, sr: int) -> bytes:
    import soundfile as sf
    buf = io.BytesIO()
    sf.write(buf, pcm, sr, format="FLAC", subtype="PCM_16")
    return buf.getvalue()


def main() -> int:
    lo = _iso_ms(_env("REPLAY_WINDOW_START"))
    hi = _iso_ms(_env("REPLAY_WINDOW_END"))
    prefix = _env("REPLAY_DEVICE_PREFIX", "")
    sim_prefix = _env("REPLAY_SIM_PREFIX", "SIM-")
    origin = _env("REPLAY_ORIGIN", "sim")
    speed = float(_env("REPLAY_SPEED", "1.0") or 1.0)
    burst_s = float(_env("REPLAY_BURST_S", "5.0") or 5.0)
    stream = _env("REPLAY_TARGET_STREAM", "audio_bursts")
    dry = _env("REPLAY_DRY_RUN", "") in ("1", "true", "yes")

    print(f"replay window {_env('REPLAY_WINDOW_START')} .. {_env('REPLAY_WINDOW_END')} "
          f"prefix={prefix!r} sim_prefix={sim_prefix!r} origin={origin} speed={speed} stream={stream}", flush=True)
    docs = catalog_docs(lo, hi, prefix)
    print(f"catalog: {len(docs)} hourly blob(s) across {len({d['device_id'] for d in docs})} device(s)", flush=True)
    if not docs:
        print("nothing to replay"); return 0

    bsc = blob_service()
    blob_container = _env("BLOB_CONTAINER", "audio")
    cont = bsc.get_container_client(blob_container)
    cpfx = blob_container + "/"
    # schedule: (offset_s_into_window, device_id, seq, pcm_burst, sr, site)
    schedule = []
    per_dev_seq: dict[str, int] = {}
    for d in sorted(docs, key=lambda x: (x["device_id"], x.get("hour_key"))):
        dev = d["device_id"]
        # catalog blob_path includes the container name ("audio/prod/..."); the
        # blob within the container is the path with that prefix stripped.
        bpath = d["blob_path"]
        if bpath.startswith(cpfx):
            bpath = bpath[len(cpfx):]
        try:
            blob = cont.get_blob_client(bpath).download_blob().readall()
            pcm, sr = decode_flac(blob)
        except Exception as e:  # noqa: BLE001
            print(f"  skip {dev} {d.get('blob_path')}: {e}", flush=True)
            continue
        # Contiguous 5 s bursts anchored at the blob's first captured_ms. Encode
        # each in-window burst to FLAC immediately so we never hold all decoded
        # PCM at once (peak stays ~one blob's worth, not the whole fleet-window).
        base = int(d.get("first_captured_ms") or 0)
        step = int(sr * burst_s)
        for i in range(0, len(pcm), step):
            chunk = pcm[i:i + step]
            if len(chunk) < step // 2:
                continue
            cap = base + int(i / sr * 1000)
            if cap < lo or cap > hi:
                continue
            per_dev_seq[dev] = per_dev_seq.get(dev, 0) + 1
            schedule.append(((cap - lo) / 1000.0, dev, per_dev_seq[dev],
                             encode_flac(chunk, sr), sr, d.get("site", "")))
        del pcm
    schedule.sort(key=lambda x: x[0])
    dur_s = (hi - lo) / 1000.0
    print(f"scheduled {len(schedule)} burst(s) over {dur_s/60:.0f} min "
          f"(~{len(schedule)*burst_s/60:.0f} burst-min); real-time ETA ~{dur_s/speed/60:.0f} min", flush=True)
    if dry or not schedule:
        by_dev = {}
        for row in schedule:
            by_dev[row[1]] = by_dev.get(row[1], 0) + 1
        for dev, n in sorted(by_dev.items()):
            print("  %s -> %s : %d bursts" % (dev, sim_prefix + dev, n), flush=True)
        print("DRY RUN — no bursts injected" if dry else "no bursts", flush=True)
        return 0

    import redis
    r = redis.from_url(_env("REDIS_URL"), decode_responses=False)
    t0 = time.time()
    sent = 0
    for offset, dev, seq, flac, sr, site in schedule:
        target = t0 + offset / speed
        now = time.time()
        if target > now:
            time.sleep(target - now)
        cap_ms = int((t0 + offset) * 1000)
        try:
            r.xadd(stream, {
                b"device_id": (sim_prefix + dev).encode(),
                b"origin": origin.encode(),
                b"seq": str(seq).encode(),
                b"captured_ms": str(cap_ms).encode(),
                b"received_ms": str(int(time.time() * 1000)).encode(),
                b"sample_rate": str(sr).encode(),
                b"duration_ms": str(int(burst_s * 1000)).encode(),
                b"codec": b"flac",
                b"site": str(site or "").encode(),
                b"audio": flac,
            })
            sent += 1
        except Exception as e:  # noqa: BLE001
            print(f"  xadd failed dev={dev} seq={seq}: {e}", flush=True)
        if sent % 60 == 0:
            print(f"  injected {sent}/{len(schedule)} ({offset/60:.0f}/{dur_s/60:.0f} min)", flush=True)
    print(f"done: injected {sent}/{len(schedule)} bursts", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
