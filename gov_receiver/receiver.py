#!/usr/bin/env python3
"""Gov dual-path receiver — A/B latency harness for the government zip feed.

Receives the SAME payload two ways and tags each as a DISTINCT device so the
pipeline's per-device timestamps (received_ms -> confirmed_ms) let you compare
ingress performance:

  * **SAS path**  : sender uploads zip to Azure Gov blob; we POLL + download.
                    device "<src>-SAS", origin "gov"          -> ARCHIVED.
  * **DIRECT path**: sender POSTs zip to our HTTP endpoint (in-memory, no blob).
                    device "<src>-RDS", origin "gov-noarchive" -> NOT archived
                    (archiver SKIP_ORIGINS includes gov-noarchive).

Both unzip {1 json, 1 wav} (wav metadata in the json), slice into 5 s FLAC
bursts, and XADD straight to the Redis `audio_bursts` stream (same downstream),
so the only difference measured is the INGRESS (blob round-trip + poll vs direct).

ONE shared secret (the container SAS string) authenticates both sender handshakes:
the blob query string AND the HTTP `Authorization: Bearer <SAS>`.

Env:
  RECV_REDIS_URL      Redis (rediss://...) for XADD
  RECV_ACCOUNT        gov blob account (govinboundmchmr)
  RECV_CONTAINER      gov blob container (inbound)
  RECV_ACCOUNT_KEY    account key (OURS — poller list/read/delete; NOT the sender's)
  RECV_SAS            the container SAS token string (sender's one secret; also the HTTP bearer)
  RECV_HTTP_PORT      direct-path port (default 8099)
  RECV_POLL_S         blob poll interval seconds (default 3)
  RECV_MODE           poll (default, legacy all-in-one) | dispatch | worker

Queue architecture (RECV_MODE=dispatch + a fleet of RECV_MODE=worker replicas):
OCONUS traffic is CONTINUOUS, not bursty, so the single fixed-interval
poll-and-process replica is the wrong shape. Split it:

  dispatch : ONE replica. Lists the container (cheap, ~ms) and enqueues each
             new blob name onto a Storage Queue exactly once (Redis SETNX
             marker). Keeps the DIRECT HTTP path. Does NOT download/process.
  worker   : N replicas, KEDA-scaled on queue depth. Dequeue under a
             visibility timeout (safe multi-replica, no double-processing),
             download, process, delete blob, ack message. Poison messages
             (dequeue_count > RECV_MAX_DEQUEUE) park the blob in the quarantine container.

Workers ALSO understand Event Grid BlobCreated JSON, so when the
Microsoft.EventGrid provider gets registered on this subscription
(blocked today: RG-scoped account cannot register providers), true push is
just: create the subscription -> this queue, stop the dispatcher's listing.
"""
from __future__ import annotations

import base64
import concurrent.futures
import io
import json as jsonlib
import logging
import os
import signal
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import redis
import soundfile as sf
from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import ContainerClient

# Module-level ON PURPOSE: a missing/broken geo_site must kill the container at
# STARTUP (a visible deploy failure), not per-packet after blobs are already
# being consumed — 2026-07-08 the owa-geo-v2 image shipped without geo_site.py
# and the lazy in-function import destroyed the sender's first 19 real packets.
from geo_site import locate

log = logging.getLogger("gov_receiver")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# The azure-storage-blob SDK logs every HTTP request/response at INFO, which
# drowns the receiver's OWN logs — during the 2026-07-11 surge the log ring held
# only seconds and incident triage was blind. Silence the SDK's HTTP chatter.
for _noisy in ("azure.core.pipeline.policies.http_logging_policy", "azure.storage"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# Set on SIGTERM so the poller finishes its in-flight batch (blobs it already
# downloaded) before the container exits, instead of leaving a swap gap.
_stop_poll = threading.Event()

REDIS_URL = os.environ["RECV_REDIS_URL"]
ACCOUNT = os.environ.get("RECV_ACCOUNT", "govinboundmchmr")
CONTAINER = os.environ.get("RECV_CONTAINER", "inbound")
# Poison zips go to a DEDICATED container (30-day TTL) instead of an inbound/failed/
# prefix, so the inbound container stays flat (only the real backlog) — lets KEDA
# scale on a plain blob count and gives a clean place to research bad zips.
QUARANTINE_CONTAINER = os.environ.get("RECV_QUARANTINE_CONTAINER", "quarantine")
ACCOUNT_KEY = os.environ.get("RECV_ACCOUNT_KEY", "")
SAS = os.environ.get("RECV_SAS", "")           # sender's one secret + HTTP bearer
HTTP_PORT = int(os.environ.get("RECV_HTTP_PORT", "8099"))
POLL_S = float(os.environ.get("RECV_POLL_S", "3"))
# Process this many zips concurrently per poll pass. The old serial loop couldn't
# keep up under the 2026-07-11 OCONUS surge (~7x baseline) and — worse — processed
# blobs in the SDK's lexicographic order, so a burst of GE.* zips starved SH.* at
# the head of the queue (Shaw archival fell to ~1% for a couple hours).
POLL_CONCURRENCY = int(os.environ.get("RECV_POLL_CONCURRENCY", "8"))
# SAS/blob listener gate. RECV_POLL_ENABLED=0 leaves the DIRECT HTTP path serving
# but does NOT start the blob poller — so uploaded *.zip blobs ACCUMULATE in the
# container (not consumed/deleted) and can be inspected before we trust ingest.
POLL_ENABLED = os.environ.get("RECV_POLL_ENABLED", "1").strip().lower() in ("1", "true", "yes")
# Ring choice is GEOGRAPHIC (2026-07-04): US stations (50 states + DC) → the
# QUAD ring (Angels Envy/GANON cascade); OCONUS (foreign, territories, open
# water) → the OWA ring (Thrifty → detections direct). Unknown location → OWA
# (the gov feed's growth is OCONUS) with a log warning. RECV_STREAM is honored
# as a legacy override for the OWA ring name.
QUAD_STREAM = os.environ.get("RECV_QUAD_STREAM", "audio_bursts")
OWA_STREAM = os.environ.get("RECV_OWA_STREAM",
                            os.environ.get("RECV_STREAM", "audio_bursts_owa"))
MAXLEN = int(os.environ.get("RECV_MAXLEN", "10000"))         # OWA ring (ours alone;
# raised 2000->10000 2026-07-16 now that the archiver consumes audio_bursts_owa —
# a small ring could trim unread bursts if the archiver briefly falls behind)
# No-position stations (Null Island): FULLY ingested — bursts land on this ring,
# which NO detector consumes (a detection without a position is junk), so they
# get liveness/SoH/metadata/counts like any station, minus detection. A pin in
# STATION_LOC (or a real GPS fix) flips them to a real ring on the next upload.
HOLD_STREAM = os.environ.get("RECV_HOLD_STREAM", "audio_bursts_hold")
HOLD_MAXLEN = int(os.environ.get("RECV_HOLD_MAXLEN", "1000"))
# The QUAD ring is SHARED with the whole phone fleet and capped at 10000 by its
# producers — the lowest producer maxlen wins the XADD trim, so writing it with
# the OWA-sized 2000 was silently trimming the fleet ring to ~1/5 retention.
QUAD_MAXLEN = int(os.environ.get("RECV_QUAD_MAXLEN", "10000"))
BURST_S = float(os.environ.get("RECV_BURST_S", "5"))
BLOB_HOST = f"https://{ACCOUNT}.blob.core.usgovcloudapi.net"
# ---- queue architecture (RECV_MODE=dispatch|worker) --------------------------
MODE = os.environ.get("RECV_MODE", "poll").strip().lower()   # poll|dispatch|worker
QUEUE_NAME = os.environ.get("RECV_QUEUE", "gov-inbound-events")
QUEUE_HOST = f"https://{ACCOUNT}.queue.core.usgovcloudapi.net"
# Visibility timeout: a dequeued message is invisible to peers this long; a
# crashed worker's message simply reappears. Must exceed worst-case
# download+decode+xadd by a wide margin (observed ~2 s).
VISIBILITY_S = int(os.environ.get("RECV_QUEUE_VISIBILITY_S", "180"))
MAX_DEQUEUE = int(os.environ.get("RECV_MAX_DEQUEUE", "4"))
WORKER_CONCURRENCY = int(os.environ.get("RECV_WORKER_CONCURRENCY", "4"))
# Empty-queue idle tick. Storage queues have no server-side long-poll, so this
# is the dequeue latency floor when traffic is sparse; each check is one cheap
# HTTP call, so a sub-second tick costs ~nothing and keeps push-like latency.
WORKER_IDLE_S = float(os.environ.get("RECV_WORKER_IDLE_S", "0.25"))
# Enqueue-once marker TTL. If a message is still queued when this lapses the
# dispatcher may enqueue a duplicate — harmless: the second worker finds the
# blob already deleted and just acks.
ENQ_MARK_TTL_S = int(os.environ.get("RECV_ENQ_MARK_TTL_S", "3600"))

_r = redis.from_url(REDIS_URL, decode_responses=False)

# Ops stats for the admin /pipeline "Gov feed" panel (Redis hash, best-effort —
# stats must NEVER break ingest). Counters persist across restarts.
STATS_KEY = "gov:stats"


def _stat(mapping=None, incr=None) -> None:
    try:
        if mapping:
            _r.hset(STATS_KEY, mapping={k: str(v) for k, v in mapping.items()})
        for field, n in (incr or {}).items():
            _r.hincrby(STATS_KEY, field, n)
    except Exception:  # noqa: BLE001
        pass


def _flac(samples: np.ndarray, sr: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, samples, sr, format="FLAC")
    return buf.getvalue()


# Gov feed group code -> canonical admin site name (admin site.py KNOWN_SITES).
# The sender's `group` is an opaque code ("HI"); map it to the operator-facing
# site. Extend as new gov groups/locations come online.
GROUP_SITE = {"HI": "Honolulu", "SH": "Shaw"}
# Known groups' US-ness (rings for mapped groups without trusting per-upload
# GPS): Hawaii → quad; Shaw AFB (South Carolina) → quad. A mapped group NOT
# listed here falls back to geolocation (see _site_ring_for) rather than OWA.
GROUP_US = {"HI": True, "SH": True}

# Site bucket for any station with no usable position (0/0 or missing) that has
# no fixed-location override. These are archived only — never detected (see the
# NULL ISLAND branch in handle()).
NULL_ISLAND_SITE = "Null Island"

# Fixed ground-station coordinates for stations whose uploads report no GPS fix
# (location absent or 0/0). Source: CAO Site Tracker (2026-07). device_id ->
# (lat, lon, site). These are surveyed emplacement locations, so they beat a
# missing/zero self-report; the site is the tracker's country (authoritative at
# the Israel/Jordan border, where a reverse-geocode of the point can land in the
# wrong country). All are OCONUS → OWA ring. Applied ONLY when the upload's own
# location is missing/0-0 (see _missing_loc), so a station that starts sending a
# real GPS fix is never overridden. Add a row as new no-GPS stations come online.
STATION_LOC = {
    "MV11A": (30.2851, 35.0111, "Israel"),
    "MV12A": (29.5779, 47.4335, "Kuwait"),
    "MV28A": (29.530492, 47.657242, "Kuwait"),
    "MV30A": (30.121124, 34.786727, "Israel"),
    "MV32A": (31.425, 36.7241, "Jordan"),
    "MV35A": (31.522122, 36.54107, "Jordan"),
}


def _missing_loc(lat, lon) -> bool:
    """True when an upload carries no usable GPS fix: non-numeric, or the 0/0
    null-island sentinel that a station with no lock reports."""
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return True
    return lat == 0 and lon == 0


def _site_ring_for(group, lat=None, lon=None) -> tuple[str, str]:
    """(site, stream) for a station.

    Site: mapped group; unmapped group verbatim; no group → geolocated
    (US state / country / water body).
    Ring: US (50 states + DC) → QUAD_STREAM; OCONUS/water → OWA_STREAM;
    undeterminable (no group knowledge AND no usable location) → OWA + warn.
    """
    g = str(group or "").strip()
    if g and g.upper() in GROUP_SITE:
        site = GROUP_SITE[g.upper()]
        # GROUP_US wins when set; else geolocate (don't silently default to OWA).
        us = GROUP_US[g.upper()] if g.upper() in GROUP_US else locate(lat, lon)["us"]
    elif g:
        # Unmapped group: geolocate rather than leaking the raw code as the site
        # label. The group is still preserved in the device_id (GOV-<GROUP>-<hash>).
        info = locate(lat, lon)
        site, us = info["site"], info["us"]
    else:
        info = locate(lat, lon)
        site, us = info["site"], info["us"]
    if us is None:
        log.warning("ring undeterminable (group=%r, loc=%s) — defaulting to OWA",
                    g or None, "y" if isinstance(lat, (int, float)) else "n")
        us = False
    return site, (QUAD_STREAM if us else OWA_STREAM)


def _device_fallback(group, lat, lon) -> str:
    """Stable synthetic id for an upload with NO device_id. The old literal
    "GOV" collapsed every id-less sender into one device; instead derive a
    deterministic id from what does distinguish stations — group + coarse
    location (2 decimals ≈ 1.1 km, GPS-jitter safe): GOV-<GROUP>-<hash> /
    GOV-<hash>. Senders with identical metadata are genuinely
    indistinguishable and share an id (transport-level trust only)."""
    import hashlib
    g = str(group or "").strip().upper()
    la = f"{lat:.2f}" if isinstance(lat, (int, float)) else ""
    lo = f"{lon:.2f}" if isinstance(lon, (int, float)) else ""
    if not (g or la):
        return "GOV-UNKNOWN"
    h = hashlib.sha1(f"{g}|{la}|{lo}".encode()).hexdigest()[:6].upper()
    return f"GOV-{g}-{h}" if g else f"GOV-{h}"


def _num_bytes(v) -> bytes:
    """Encode a numeric location field, or empty bytes when absent/non-numeric."""
    return str(v).encode() if isinstance(v, (int, float)) else b""


def _parse_start_ms(s) -> int | None:
    """Parse the gov feed's capture time to epoch ms, or None if unusable.

    The sender does NOT send `captured_ms`; it sends `start_time` as a UTC string
    'YYYY-MM-DD HH:MM:SS[.fraction]' (RedVox/ENSCO). strptime's %f caps at 6
    fractional digits and the feed sends more, so split on '.' and add the
    fractional seconds as a float (sub-ms here — the whole seconds carry it)."""
    if not isinstance(s, str) or not s.strip():
        return None
    date_part, _, frac = s.strip().replace("T", " ").partition(".")
    try:
        dt = datetime.strptime(date_part, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    ms = int(dt.timestamp() * 1000)
    if frac:
        try:
            ms += int(float("0." + frac) * 1000)
        except ValueError:
            pass
    return ms


def _xadd(*, stream, device_id, seq, sr, captured_ms, audio, site, origin, transport,
          duration_ms, lat=None, lon=None, alt=None):
    now_ms = int(time.time() * 1000)
    fields = {
        b"device_id": device_id.encode(), b"session_id": b"gov",
        b"seq": str(seq).encode(), b"sample_rate": str(sr).encode(), b"codec": b"flac",
        b"duration_ms": str(duration_ms).encode(), b"captured_ms": str(captured_ms).encode(),
        b"received_ms": str(now_ms).encode(),
        b"lat": _num_bytes(lat), b"lon": _num_bytes(lon), b"alt": _num_bytes(alt),
        b"site": site.encode(), b"origin": origin.encode(),
        b"message_id": str(uuid.uuid4()).encode(), b"boot_id": b"gov",
        b"kid": b"", b"signature_verified": b"0", b"transport": transport.encode(),
        b"audio": audio,
    }
    _r.xadd(stream, fields,
            maxlen=(QUAD_MAXLEN if stream == QUAD_STREAM else MAXLEN), approximate=True)


def handle(zip_bytes: bytes, path_tag: str, origin: str, transport: str, ingress_ms: int) -> bool:
    """Unzip {json, wav}, slice to 5 s FLAC bursts, XADD as '<src>-<path_tag>'.

    No-position uploads (Null Island) are ingested NORMALLY onto the hold ring
    (never detected); the blob is consumed like any other. The old held/
    retention is gone — the existing held/ backlog ages out via the
    held-retention-14d lifecycle policy."""
    t0 = time.time()
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
        jname = next(n for n in z.namelist() if n.lower().endswith(".json"))
        wname = next(n for n in z.namelist() if n.lower().endswith(".wav"))
        meta = jsonlib.loads(z.read(jname))
        wav_bytes = z.read(wname)
    # Sensor location first — it feeds both the site fallback (geolocated) and
    # the synthetic device id (RedVox/ENSCO nests it under `location`).
    loc = meta.get("location") or {}
    lat, lon, alt = loc.get("latitude"), loc.get("longitude"), loc.get("altitude")
    # Blob is the sole production path now (A/B done), so the device id is the
    # sender's device_id verbatim — no "-SAS" path suffix; an id-less upload
    # gets a stable synthetic GOV-<group>-<hash> id (never the shared "GOV").
    # Site: mapped group (HI -> Honolulu); unmapped group verbatim; no group ->
    # geolocated from lat/lon (US state / country / water body).
    src = str(meta.get("device_id") or "").strip() or _device_fallback(meta.get("group"), lat, lon)
    group = meta.get("group")
    g_up = str(group or "").strip().upper()
    # Location resolution, in priority order:
    #  1. Fixed-station override — a known no-GPS station (STATION_LOC) that
    #     reports 0/0 gets its surveyed coords + site (OWA ring) instead of
    #     being binned to Null Island. Only fires on a missing/0-0 self-report.
    #  2. NULL ISLAND — any other station with no usable position (0/0 or missing)
    #     is assigned the "Null Island" site and processed NORMALLY (bursts,
    #     liveness, SoH, metadata, counts) onto the HOLD ring, which no detector
    #     consumes — a detection from a station with no known position can't be
    #     geolocated. The blob is consumed like any other (the old held/
    #     retention is retired; its backlog ages out via lifecycle). Applies
    #     even to mapped-group stations — the group is a program label, not a
    #     reliable location (e.g. SH devices span 4 states).
    #  3. Normal — mapped group and/or a real fix → _site_ring_for.
    pin = STATION_LOC.get(src)
    if pin and _missing_loc(lat, lon):
        lat, lon, site = pin[0], pin[1], pin[2]
        stream = OWA_STREAM
        log.info("[%s] %s: forced fixed location %.5f,%.5f site=%s (upload had no GPS)",
                 path_tag, src, lat, lon, site)
    elif _missing_loc(lat, lon):
        site, stream = NULL_ISLAND_SITE, HOLD_STREAM
        log.warning("[%s] %s: no position (loc=%s) — site %r, ingesting to hold "
                    "ring (processed normally, never detected)",
                    path_tag, src, "0/0" if isinstance(lat, (int, float)) else "missing",
                    NULL_ISLAND_SITE)
    else:
        site, stream = _site_ring_for(group, lat, lon)
    try:  # ops breadcrumb: first sighting of a station = auto-created device
        if not _r.hexists(b"sensors:audio", src.encode()):
            log.info("[%s] NEW station auto-created: device=%s site=%s loc=%s",
                     path_tag, src, site, "y" if isinstance(lat, (int, float)) else "n")
    except Exception:  # noqa: BLE001 — breadcrumb only, never blocks ingest
        pass
    # Real capture time: `captured_ms` if the sender ever adds it, else parse
    # `start_time`; only fall back to the blob/ingress time if BOTH are missing
    # (that fallback stamps ~upload time, not recording time — avoid it).
    captured_ms = (meta.get("captured_ms") if isinstance(meta.get("captured_ms"), (int, float))
                   else _parse_start_ms(meta.get("start_time")))
    if captured_ms is None:
        captured_ms = ingress_ms
        log.warning("[%s] %s: no captured_ms/start_time — using ingress time", path_tag, src)
    captured_ms = int(captured_ms)
    device_id = src

    # Preserve the COMPLETE packet metadata for every gov station — every field
    # the sender passes, including ones we don't route on (redvox_id, sensor_id,
    # modality, num_channels, data_file, start/end_time, and any future keys) so
    # nothing is lost even when unused. Latest-value hash keyed by device_id;
    # unconditional (not ring-gated like the liveness heartbeat) so it covers ALL
    # stations. Best-effort — a write hiccup never blocks ingest.
    try:
        _r.hset(b"sensors:gov_meta", device_id.encode(),
                jsonlib.dumps({"meta": meta, "recv_ms": int(time.time() * 1000)},
                              separators=(",", ":")).encode())
    except Exception:  # noqa: BLE001 — metadata capture is best-effort
        pass

    data, sr = sf.read(io.BytesIO(wav_bytes), dtype="int16", always_2d=True)
    sr = int(meta.get("sample_rate") or sr)  # json wav-info wins if present
    step = int(sr * BURST_S)
    # Multi-channel packets (MV stations carry num_channels>1) are stored as SEPARATE
    # channels on the same physical sensor: each channel gets its own device id,
    # suffixed _1.._N, sharing the base station's site + location. A single-channel
    # packet keeps the bare device_id (unchanged behavior). The WAV's real channel
    # count is authoritative; meta.num_channels is a cross-check only.
    n_ch = data.shape[1]
    _mnch = meta.get("num_channels")
    if _mnch is not None and str(_mnch).isdigit() and int(_mnch) != n_ch:
        log.warning("[%s] %s: num_channels meta=%s != WAV %d channel(s); using WAV",
                    path_tag, src, _mnch, n_ch)
    ch_devices = ([device_id] if n_ch == 1
                  else ["%s_%d" % (device_id, c + 1) for c in range(n_ch)])
    n = 0
    for ci, ch_device in enumerate(ch_devices):
        ch = data[:, ci]
        seq = 0
        for i in range(0, len(ch), step):
            chunk = ch[i:i + step]
            if len(chunk) < step // 2:  # drop a tiny trailing remainder
                break
            _xadd(stream=stream, device_id=ch_device, seq=seq, sr=sr,
                  captured_ms=captured_ms + int(i / sr * 1000),  # offset by real samples
                  audio=_flac(chunk, sr), site=site, origin=origin, transport=transport,
                  duration_ms=int(len(chunk) / sr * 1000),       # actual, not assumed 5 s
                  lat=lat, lon=lon, alt=alt)
            seq += 1
        n = seq  # bursts per channel (equal across channels; used by stamps/logs below)
    ring_label = ("quad" if stream == QUAD_STREAM
                  else "hold" if stream == HOLD_STREAM else "owa")
    # Audio-delivery liveness for the admin Sensors page. The AST voice gate
    # stamps sensors:audio for the QUAD ring only (it's a sidecar on audio_bursts);
    # OWA-ring (OCONUS → Thrifty) stations have NO other stamper, so they never
    # appear despite ingesting + detecting fine. Stamp it here for OWA devices —
    # same schema the AST gate writes, so list_sensors renders them identically.
    if stream in (OWA_STREAM, HOLD_STREAM) and n > 0:
        try:
            hb = jsonlib.dumps({
                "last_ms": captured_ms,
                "recv_ms": int(time.time() * 1000),
                "site": site, "origin": origin, "sample_rate": str(sr),
                "lat": "" if lat is None else str(lat),
                "lon": "" if lon is None else str(lon),
                "alt": "" if alt is None else str(alt),
                "ring": ring_label,  # "owa" detected · "hold" stored-only (no GPS, no detection)
            })
            p = _r.pipeline(transaction=False)
            for ch_device in ch_devices:   # each channel is its own sensor row
                p.hset(b"sensors:audio", ch_device.encode(), hb.encode())
                p.hincrby(b"sensors:audio_count", ch_device.encode(), n)
            p.execute()
        except Exception:  # noqa: BLE001 — liveness stamp is best-effort, never blocks ingest
            pass
    # SoH: newer ENSCO packets carry {"soh": {"battery_percent", "temperature_c"}}
    # (first seen on the 2026-07 OCONUS wave — EJ/EE/EP/HM/GM stations). Stamp it
    # into sensors:soh in the SAME camelCase schema the signed phone path writes,
    # so the admin Sensors page renders battery/temp for gov stations with no
    # admin change. Best-effort: SoH display must never block audio ingest.
    soh = meta.get("soh")
    if isinstance(soh, dict) and soh:
        try:
            batt = soh.get("battery_percent")
            temp = soh.get("temperature_c")
            rec = {
                "sohReportedAtMs": captured_ms,
                "deviceType": "ENSCO station",
            }
            if isinstance(batt, (int, float)):
                rec["batteryPercent"] = int(batt)
            if isinstance(temp, (int, float)):
                rec["batteryTemperatureDeciC"] = int(temp * 10)
            if isinstance(lat, (int, float)):
                rec["latitude"] = lat
            if isinstance(lon, (int, float)):
                rec["longitude"] = lon
            if isinstance(alt, (int, float)):
                rec["altitude"] = alt
            # Same normalization as the /v1/soh writer: gov feeds report bare
            # lat/lon with no location object, so synthesize one (ts = capture time)
            # — else the admin fix-time indicator reads "no GPS fix" despite real
            # coordinates. 0/0 and non-numeric coords are not a real fix.
            if (isinstance(lat, (int, float)) and isinstance(lon, (int, float))
                    and not (lat == 0 and lon == 0)):
                rec["location"] = {"ts": captured_ms, "accM": None,
                                   "lat": lat, "lon": lon}
            blob = jsonlib.dumps(rec).encode()
            for ch_device in ch_devices:   # SoH per channel-sensor
                _r.hset(b"sensors:soh", ch_device.encode(), blob)
        except Exception:  # noqa: BLE001
            pass
    ingress_lat = int(time.time() * 1000) - ingress_ms
    log.info("[%s] %s: %d bursts, cap=%s ingress->xadd %dms, decode+enc %.0fms (site=%s, ring=%s, loc=%s)",
             path_tag, device_id, n, captured_ms, ingress_lat,
             (time.time() - t0) * 1000, site, ring_label,
             "y" if lat is not None else "n")
    _stat(mapping={"last_zip_ms": int(time.time() * 1000), "last_device": device_id,
                   "last_site": site, "last_ring": ring_label},
          incr={"zips_ok": 1, "bursts_total": n})
    return False   # legacy signature: callers no longer park anything under held/


# ---- SAS path: poll the gov blob, download, process, delete -----------------
def _process_zip(cc, name: str, up_ms: int) -> None:
    """Download → handle → (park in quarantine container on error) → delete. Runs in a worker
    thread; handle()/Redis/soundfile are all thread-safe. NEVER destroys a packet a
    bug couldn't process (the 2026-07-08 lesson: delete-in-finally ate 19 packets)."""
    try:
        data = cc.download_blob(name).readall()
    except Exception as e:  # noqa: BLE001 — list/download race; just retry next pass
        log.warning("download %s failed: %s — retry next pass", name, e)
        return
    try:
        handle(data, "SAS", "gov", "gov-sas", up_ms)
    except Exception as e:  # noqa: BLE001 — failure → park bytes under failed/ THEN
        try:                # consume, so data survives + the queue can't wedge on a
            _park_quarantine(name, data)  # poison zip.
            log.error("SAS zip %s FAILED (%s) — parked in quarantine/, not ingested", name, e)
            _stat(mapping={"last_fail_ms": int(time.time() * 1000),
                           "last_fail_blob": name}, incr={"zips_failed": 1})
        except Exception:  # noqa: BLE001 — even quarantine failed: leave original for retry
            log.error("SAS zip %s failed AND quarantine failed — left in place", name)
            return
    try:
        cc.delete_blob(name)  # consume
    except Exception as e:  # noqa: BLE001
        log.warning("delete %s failed: %s", name, e)


def poll_blob() -> None:
    cc = ContainerClient(account_url=BLOB_HOST, container_name=CONTAINER, credential=ACCOUNT_KEY)
    log.info("SAS path: polling %s/%s every %.0fs (concurrency=%d)",
             ACCOUNT, CONTAINER, POLL_S, POLL_CONCURRENCY)
    with concurrent.futures.ThreadPoolExecutor(max_workers=POLL_CONCURRENCY) as pool:
        while not _stop_poll.is_set():
            _stat(mapping={"last_poll_ms": int(time.time() * 1000),
                           "mode": "poll"})  # poller liveness
            try:
                # Skip non-zips AND our quarantine prefix (failed/*.zip would re-list
                # forever). FAIR ORDER: process OLDEST-uploaded first across ALL
                # stations, not the SDK's lexicographic name order — else a surge from
                # an early-sorting site (GE.*) starves later ones (SH.*) at the head of
                # the queue. Concurrency drains the whole listed batch in parallel so
                # no station backs up behind another.
                blobs = _list_root_zips(cc)
                # Publish the queue depth so the admin pipeline page can show "poller
                # behind" (the head-of-line-blocking signal) without listing the blob
                # container itself. Cheap: one hset folded into the liveness stat.
                _stat(mapping={"inbound_backlog": len(blobs)})
                if blobs:
                    futs = []
                    for name, lm in blobs:
                        if _stop_poll.is_set():
                            break  # graceful: stop taking new work, let in-flight finish
                        up_ms = int(lm.timestamp() * 1000) if lm else int(time.time() * 1000)
                        futs.append(pool.submit(_process_zip, cc, name, up_ms))
                    concurrent.futures.wait(futs)
                    if not _stop_poll.is_set():
                        continue  # drain hard: re-list immediately instead of sleeping
            except Exception as e:  # noqa: BLE001
                log.warning("SAS poll error: %s", e)
            _stop_poll.wait(POLL_S)  # interruptible sleep — wakes immediately on SIGTERM
    log.info("SAS poller stopped (SIGTERM) — in-flight batch drained")


# ---- QUEUE path: dispatcher (list -> enqueue) + workers (dequeue -> process) --
def _queue_client():
    from azure.storage.queue import QueueClient
    return QueueClient(QUEUE_HOST, queue_name=QUEUE_NAME, credential=ACCOUNT_KEY)


_qcc = None
_qcc_lock = threading.Lock()


def _park_quarantine(name: str, data: bytes) -> None:
    """Park a poison zip in the dedicated quarantine container (30-day TTL) instead
    of an inbound/failed/ prefix. Lazy, thread-safe (shared like the inbound client)."""
    global _qcc
    if _qcc is None:
        with _qcc_lock:
            if _qcc is None:
                _qcc = ContainerClient(account_url=BLOB_HOST,
                                       container_name=QUARANTINE_CONTAINER, credential=ACCOUNT_KEY)
    _qcc.upload_blob(name, data, overwrite=True)



def _list_root_zips(cc):
    """Shallow-list ONLY root-level *.zip blobs. Azure listing is prefix-
    inclusive, so a flat list_blobs() enumerates the whole container — including
    the tens of thousands of retained held/ zips — turning a "cheap" pass into a
    multi-page, tens-of-seconds crawl (2026-07-16: 27.7k held/ blobs pushed
    discovery latency to ~28 s and produced the sawtooth backlog). The '/'
    delimiter makes the service return held// failed/ as single prefix stubs
    instead of their contents."""
    from azure.storage.blob import BlobPrefix
    out = []
    for b in cc.walk_blobs(delimiter="/"):
        if isinstance(b, BlobPrefix):
            continue                      # held/, failed/ — skipped server-side
        if b.name.lower().endswith(".zip"):
            out.append((b.name, b.last_modified))
    out.sort(key=lambda t: t[1] or datetime.min.replace(tzinfo=timezone.utc))
    return out

def dispatch_loop() -> None:
    """ONE replica: list the container, enqueue each new blob name exactly once.
    No download, no processing — a list pass is milliseconds, so discovery
    latency is ~POLL_S while the heavy work scales horizontally in workers."""
    qc = _queue_client()
    cc = ContainerClient(account_url=BLOB_HOST, container_name=CONTAINER, credential=ACCOUNT_KEY)
    log.info("dispatcher: %s/%s -> queue %r every %.0fs", ACCOUNT, CONTAINER, QUEUE_NAME, POLL_S)
    while not _stop_poll.is_set():
        try:
            depth = qc.get_queue_properties().approximate_message_count or 0
        except Exception:  # noqa: BLE001
            depth = -1     # unknown — health page shows '?'
        _stat(mapping={"last_poll_ms": int(time.time() * 1000),
                       "mode": "dispatch", "queue_depth": depth})
        try:
            t_list = time.time()
            # Shallow root-only listing (fair order: oldest upload first).
            blobs = _list_root_zips(cc)
            _stat(mapping={"inbound_backlog": len(blobs),
                           "list_ms": int((time.time() - t_list) * 1000)})
            enq = 0
            for name, lm in blobs:
                if _stop_poll.is_set():
                    break
                # SETNX marker = enqueue-once across passes AND restarts.
                if _r.set(f"gov:enq:{name}".encode(), b"1", nx=True, ex=ENQ_MARK_TTL_S):
                    up_ms = int(lm.timestamp() * 1000) if lm else int(time.time() * 1000)
                    qc.send_message(jsonlib.dumps({"blob": name, "up_ms": up_ms}))
                    enq += 1
            if enq:
                log.info("dispatcher: enqueued %d new blob(s)", enq)
        except Exception as e:  # noqa: BLE001
            log.warning("dispatch error: %s", e)
        _stop_poll.wait(POLL_S)
    log.info("dispatcher stopped (SIGTERM)")


def _msg_blob(content) -> tuple[str, int]:
    """Queue message -> (blob_name, upload_ms). Accepts our dispatcher JSON, a
    bare blob name, or an Event Grid BlobCreated event (raw or base64) so a
    future Event Grid subscription can feed the SAME queue unchanged."""
    now_ms = int(time.time() * 1000)
    if isinstance(content, bytes):
        content = content.decode(errors="replace")
    text = (content or "").strip()
    j = None
    for candidate in (text,):
        try:
            j = jsonlib.loads(candidate)
            break
        except ValueError:
            try:
                j = jsonlib.loads(base64.b64decode(candidate))
                break
            except Exception:  # noqa: BLE001
                pass
    if isinstance(j, dict):
        if "blob" in j:  # dispatcher format
            return str(j["blob"]), int(j.get("up_ms") or now_ms)
        data = j.get("data") or {}
        url = data.get("url") or ""
        if url and f"/{CONTAINER}/" in url:  # Event Grid BlobCreated
            return url.split(f"/{CONTAINER}/", 1)[1], now_ms
    return text, now_ms


def _work_one(qc, cc, msg) -> None:
    """Process one queue message: download -> handle -> delete blob -> ack.
    Retries ride the visibility timeout; repeated failures park the blob under
    failed/ (never destroy a packet a bug couldn't process)."""
    name, up_ms = _msg_blob(msg.content)
    if not name or not name.lower().endswith(".zip") or name.startswith("failed/"):
        qc.delete_message(msg)
        return
    if (msg.dequeue_count or 0) > MAX_DEQUEUE:
        try:  # poison: park what's left, then drop the message
            data = cc.download_blob(name).readall()
            _park_quarantine(name, data)
            cc.delete_blob(name)
            log.error("POISON %s after %d attempts — parked in quarantine/",
                      name, msg.dequeue_count)
            _stat(mapping={"last_fail_ms": int(time.time() * 1000),
                           "last_fail_blob": name}, incr={"zips_failed": 1})
        except Exception:  # noqa: BLE001 — blob already gone or unreachable
            pass
        qc.delete_message(msg)
        return
    try:
        data = cc.download_blob(name).readall()
    except ResourceNotFoundError:
        qc.delete_message(msg)   # a peer already consumed it (duplicate message)
        return
    except Exception as e:  # noqa: BLE001 — transient: retry via visibility timeout
        log.warning("download %s failed: %s — retry after visibility", name, e)
        return
    try:
        handle(data, "QUE", "gov", "gov-queue", up_ms)
    except Exception as e:  # noqa: BLE001
        try:
            _park_quarantine(name, data)
            cc.delete_blob(name)
            log.error("zip %s FAILED (%s) — parked in quarantine/, not ingested", name, e)
            _stat(mapping={"last_fail_ms": int(time.time() * 1000),
                           "last_fail_blob": name}, incr={"zips_failed": 1})
            qc.delete_message(msg)
        except Exception:  # noqa: BLE001 — quarantine failed too: retry via visibility
            log.error("zip %s failed AND quarantine failed — retry after visibility", name)
        return
    try:
        cc.delete_blob(name)     # consume
    except Exception as e:  # noqa: BLE001
        log.warning("delete %s failed: %s", name, e)
    qc.delete_message(msg)


def worker_loop() -> None:
    """KEDA-scaled replicas: drain the queue concurrently. Visibility timeouts
    make multi-replica dequeue safe — a message is owned or it isn't."""
    qc = _queue_client()
    cc = ContainerClient(account_url=BLOB_HOST, container_name=CONTAINER, credential=ACCOUNT_KEY)
    me = os.environ.get("HOSTNAME", f"worker-{uuid.uuid4().hex[:6]}")
    log.info("worker: consuming queue %r (visibility=%ds, concurrency=%d)",
             QUEUE_NAME, VISIBILITY_S, WORKER_CONCURRENCY)
    hb_next = 0.0
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKER_CONCURRENCY) as pool:
        while not _stop_poll.is_set():
            if time.time() >= hb_next:   # replica-liveness beacon for the health page
                try:
                    _r.set(f"gov:worker:{me}".encode(), b"1", ex=30)
                except Exception:  # noqa: BLE001
                    pass
                hb_next = time.time() + 10
            try:
                msgs = qc.receive_messages(max_messages=WORKER_CONCURRENCY * 2,
                                           visibility_timeout=VISIBILITY_S)
                futs = [pool.submit(_work_one, qc, cc, m) for m in msgs]
                if futs:
                    concurrent.futures.wait(futs)
                    continue          # drain hard while there is work
            except Exception as e:  # noqa: BLE001
                log.warning("worker error: %s", e)
                _stop_poll.wait(3)
                continue
            _stop_poll.wait(WORKER_IDLE_S)   # empty queue — short idle tick
    log.info("worker stopped (SIGTERM) — in-flight batch drained")


# ---- DIRECT path: HTTP endpoint the sender POSTs the zip to ------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet default access log
        pass

    def do_GET(self):
        if self.path.rstrip("/") in ("/healthz", ""):
            self.send_response(200); self.end_headers(); self.wfile.write(b'{"ok":true}')
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path.rstrip("/") != "/gov/upload":
            self.send_error(404); return
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if not SAS or token != SAS:
            self.send_error(401, "bad bearer"); return
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n)
        try:
            handle(body, "RDS", "gov-noarchive", "gov-direct", int(time.time() * 1000))
        except Exception as e:  # noqa: BLE001
            self.send_error(400, str(e)[:120]); return
        self.send_response(202); self.end_headers(); self.wfile.write(b'{"ok":true}')


_httpd: ThreadingHTTPServer | None = None


def serve_http() -> None:
    global _httpd
    _httpd = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    log.info("DIRECT path: POST :%d/gov/upload (Bearer <SAS>)", HTTP_PORT)
    _httpd.serve_forever()


def _on_sigterm(signum, frame):  # noqa: ARG001
    log.info("SIGTERM — draining poller, stopping HTTP")
    _stop_poll.set()
    if _httpd is not None:  # shutdown() must run OFF the serve_forever thread
        threading.Thread(target=_httpd.shutdown, daemon=True).start()


if __name__ == "__main__":
    _r.ping()
    signal.signal(signal.SIGTERM, _on_sigterm)  # graceful drain on revision swap
    log.info("gov receiver up — mode=%s quad=%s owa=%s", MODE, QUAD_STREAM, OWA_STREAM)
    if MODE == "worker":
        # Queue consumer only: no HTTP, no listing. KEDA scales these replicas
        # on queue depth; SIGTERM drains the in-flight batch then exits.
        worker_loop()
    else:
        bg_thread = None
        if POLL_ENABLED:
            target = dispatch_loop if MODE == "dispatch" else poll_blob
            bg_thread = threading.Thread(target=target, daemon=True)
            bg_thread.start()
        else:
            log.warning("SAS/blob poller DISABLED (RECV_POLL_ENABLED=0) — *.zip blobs "
                        "will accumulate in %s/%s for inspection; DIRECT path still serves",
                        ACCOUNT, CONTAINER)
        serve_http()                     # blocks until SIGTERM shuts it down
        if bg_thread is not None:
            bg_thread.join(timeout=25)   # let the loop finish its in-flight pass
