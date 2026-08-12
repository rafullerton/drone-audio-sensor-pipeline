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
import hashlib
import io
import json as jsonlib
import logging
import os
import signal
import threading
import re
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

import numpy as np
import redis
import soundfile as sf
from azure.core import MatchConditions
from azure.core.exceptions import ResourceModifiedError, ResourceNotFoundError
from azure.storage.blob import ContainerClient

# Module-level ON PURPOSE: a missing/broken geo_site must kill the container at
# STARTUP (a visible deploy failure), not per-packet after blobs are already
# being consumed — 2026-07-08 the owa-geo-v2 image shipped without geo_site.py
# and the lazy in-function import destroyed the sender's first 19 real packets.
from geo_site import locate
from source_contract import (
    DEFAULT_GROUP_SITE,
    DEFAULT_GROUP_US,
    DEFAULT_STATION_LOC,
    device_fallback,
    missing_location,
    parse_start_ms,
    resolve_site_stream,
)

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
# How many root blobs one discovery pass takes. This is a "grab the next N and
# go" batch, NOT a scan: whichever blobs the service returns first are the ones
# we take, with no ordering, fairness, or selection logic. Re-binning moves
# processed zips out of the root, so anything still there is unprocessed by
# definition -- every candidate is equally valid and there is nothing to choose
# between them. 0 = unbounded + oldest-first sort (the old behaviour).
LIST_LIMIT = int(os.environ.get("RECV_LIST_LIMIT", "500"))
# Process this many zips concurrently per poll pass. The old serial loop couldn't
# keep up under the 2026-07-11 OCONUS surge (~7x baseline) and — worse — processed
# blobs in the SDK's lexicographic order, so a burst of GE.* zips starved SH.* at
# the head of the queue (Shaw archival fell to ~1% for a couple hours).
POLL_CONCURRENCY = int(os.environ.get("RECV_POLL_CONCURRENCY", "8"))
# SAS/blob listener gate. RECV_POLL_ENABLED=0 leaves the DIRECT HTTP path serving
# but does NOT start the blob poller — so uploaded *.zip blobs ACCUMULATE in the
# container (not consumed/deleted) and can be inspected before we trust ingest.
POLL_ENABLED = os.environ.get("RECV_POLL_ENABLED", "1").strip().lower() in ("1", "true", "yes")


def _strict_env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "true" if default else "false").strip().lower()
    if raw in {"1", "true", "yes"}:
        return True
    if raw in {"0", "false", "no"}:
        return False
    raise ValueError(f"{name} must be true/false, 1/0, or yes/no")


# Blob consumption is a stronger migration boundary than source deletion. When
# false, this process must not list, enqueue, dequeue, download, or Redis-publish
# landing Blob work. The direct HTTP endpoint remains independent and available.
BLOB_CONSUME_ENABLED = _strict_env_bool("RECV_BLOB_CONSUME_ENABLED", True)
# Re-bin each landing zip into <Y>/<M>/<D>/<H>/<sensor>/ BEFORE processing it, so
# the flat root only ever holds work that has not been picked up yet. A shallow
# root listing then stays cheap no matter how much history is retained -- the
# 2026-08-10 lesson, where 485k flat blobs pushed a full discovery sweep to ~8h
# against a 30-minute live-eligibility window, so fresh audio expired unseen.
REBIN_ENABLED = _strict_env_bool("RECV_REBIN_ENABLED", True)


class MultiBurstZip(Exception):
    """A zip that decodes to more than one burst.

    Every station in this fleet is mono and emits <= BURST_S of audio per zip,
    so one zip is exactly one burst (measured 2026-08-10 across 305 zips from
    all 39 devices: 0 multi-burst). The archived-source delete contract relies
    on that 1:1 identity -- the archiver signals "this source is archived" when
    a burst flushes, which would delete the zip prematurely if other bursts from
    it were still pending. Rather than weaken the contract for a case that does
    not occur, quarantine the zip so a human sees it.
    """
# Source deletion is a second, independent defense. Cutover sets both gates
# false before the finalizer is allowed to consume the live landing source.
# It is fail-closed by default: a repository/image rebuild may publish a packet
# to Redis, but it cannot destroy the only raw copy without an explicit opt-in.
DEFAULT_SOURCE_DELETE_ENABLED = False
SOURCE_DELETE_ENABLED = _strict_env_bool(
    "RECV_SOURCE_DELETE_ENABLED", DEFAULT_SOURCE_DELETE_ENABLED
)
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
# Match Storage Queue's normal seven-day retention window. Workers remove the
# exact generation marker only after source deletion and queue ACK both succeed.
# Retained sources keep the marker so the dispatcher cannot immediately replay
# the same bytes through Redis.
ENQ_MARK_TTL_S = int(os.environ.get("RECV_ENQ_MARK_TTL_S", "604800"))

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


def _blob_consumption_allowed(operation: str) -> bool:
    """Fail closed before any landing Blob or queue operation."""

    if BLOB_CONSUME_ENABLED:
        return True
    log.warning(
        "Blob consumption disabled by RECV_BLOB_CONSUME_ENABLED=false; "
        "skipping %s", operation,
    )
    return False


def _flac(samples: np.ndarray, sr: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, samples, sr, format="FLAC")
    return buf.getvalue()


# Gov feed group code -> canonical admin site name (admin site.py KNOWN_SITES).
# The sender's `group` is an opaque code ("HI"); map it to the operator-facing
# site. Extend as new gov groups/locations come online.
GROUP_SITE = dict(DEFAULT_GROUP_SITE)
# Known groups' US-ness (rings for mapped groups without trusting per-upload
# GPS): Hawaii → quad; Shaw AFB (South Carolina) → quad. A mapped group NOT
# listed here falls back to geolocation (see _site_ring_for) rather than OWA.
GROUP_US = dict(DEFAULT_GROUP_US)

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
STATION_LOC = dict(DEFAULT_STATION_LOC)


def _missing_loc(lat, lon) -> bool:
    """True when an upload carries no usable GPS fix: non-numeric, or the 0/0
    null-island sentinel that a station with no lock reports."""
    return missing_location(lat, lon)


def _site_ring_for(group, lat=None, lon=None) -> tuple[str, str]:
    """(site, stream) for a station.

    Site: mapped group; unmapped group verbatim; no group → geolocated
    (US state / country / water body).
    Ring: US (50 states + DC) → QUAD_STREAM; OCONUS/water → OWA_STREAM;
    undeterminable (no group knowledge AND no usable location) → OWA + warn.
    """
    return resolve_site_stream(
        group,
        lat,
        lon,
        locate=locate,
        quad_stream=QUAD_STREAM,
        owa_stream=OWA_STREAM,
        group_site=GROUP_SITE,
        group_us=GROUP_US,
    )


def _device_fallback(group, lat, lon) -> str:
    """Stable synthetic id for an upload with NO device_id. The old literal
    "GOV" collapsed every id-less sender into one device; instead derive a
    deterministic id from what does distinguish stations — group + coarse
    location (2 decimals ≈ 1.1 km, GPS-jitter safe): GOV-<GROUP>-<hash> /
    GOV-<hash>. Senders with identical metadata are genuinely
    indistinguishable and share an id (transport-level trust only)."""
    return device_fallback(group, lat, lon)


def _num_bytes(v) -> bytes:
    """Encode a numeric location field, or empty bytes when absent/non-numeric."""
    return str(v).encode() if isinstance(v, (int, float)) else b""


def _parse_start_ms(s) -> int | None:
    """Parse the gov feed's capture time to epoch ms, or None if unusable.

    The sender does NOT send `captured_ms`; it sends `start_time` as a UTC string
    'YYYY-MM-DD HH:MM:SS[.fraction]' (RedVox/ENSCO). The shared Blob-adapter
    contract accepts the feed's arbitrary fractional precision."""
    return parse_start_ms(s)


def _xadd(*, stream, device_id, seq, sr, captured_ms, audio, site, origin, transport,
          source_blob: str = "",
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
        # The binned landing path this burst came from. The archiver echoes it
        # back on flush so the zip is deleted exactly when its audio is durably
        # archived -- sound only because one zip is exactly one burst here.
        b"source_blob": source_blob.encode(),
        b"audio": audio,
    }
    _r.xadd(stream, fields,
            maxlen=(QUAD_MAXLEN if stream == QUAD_STREAM else MAXLEN), approximate=True)


def handle(zip_bytes: bytes, path_tag: str, origin: str, transport: str, ingress_ms: int,
           source_blob: str = "") -> bool:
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
    # Refuse (do not partially publish) anything that would decode to more than
    # one burst. Checked BEFORE the emit loop so no burst reaches Redis: a
    # half-published zip would be worse than a quarantined one.
    _chunks = sum(1 for i in range(0, data.shape[0], int(sr * BURST_S))
                  if len(data[i:i + int(sr * BURST_S), 0]) >= int(sr * BURST_S) // 2)
    if n_ch * max(_chunks, 1) > 1:
        raise MultiBurstZip(
            f"{n_ch} channel(s) x {_chunks} chunk(s) = "
            f"{n_ch * max(_chunks, 1)} bursts; expected exactly 1"
        )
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
            _xadd(stream=stream, device_id=ch_device, seq=seq, sr=sr, source_blob=source_blob,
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
def _process_zip(
    cc,
    name: str,
    up_ms: int,
    *,
    etag: str = "",
    version_id: str = "",
) -> None:
    """Download → handle → (park in quarantine container on error) → delete. Runs in a worker
    thread; handle()/Redis/soundfile are all thread-safe. NEVER destroys a packet a
    bug couldn't process (the 2026-07-08 lesson: delete-in-finally ate 19 packets)."""
    if not _blob_consumption_allowed("poll source processing"):
        return
    source = _QueuedSource(name, up_ms, etag, version_id)
    rebinned = False
    if REBIN_ENABLED:
        try:
            source, rebinned = _rebin(cc, source)
        except Exception as e:  # noqa: BLE001 — leave it in root and retry next pass
            log.warning("rebin %s failed: %s — retry next pass", name, e)
            return
    try:
        data, source = _download_queued_source(cc, source)
    except Exception as e:  # noqa: BLE001 — list/download race; just retry next pass
        log.warning("download %s failed: %s — retry next pass", source.name, e)
        return
    try:
        handle(data, "SAS", "gov", "gov-sas", up_ms,
               source_blob=source.name if rebinned else "")
    except Exception as e:  # noqa: BLE001 — failure → park bytes under failed/ THEN
        try:                # consume, so data survives + the queue can't wedge on a
            _park_quarantine(name, data)  # poison zip.
            log.error("SAS zip %s FAILED (%s) — parked in quarantine/, not ingested", name, e)
            _stat(mapping={"last_fail_ms": int(time.time() * 1000),
                           "last_fail_blob": name}, incr={"zips_failed": 1})
        except Exception:  # noqa: BLE001 — even quarantine failed: leave original for retry
            log.error("SAS zip %s failed AND quarantine failed — left in place", name)
            return
    if not rebinned:
        # Not binned (unparseable name, or re-binning disabled): the root copy is
        # still the only one, so the original delete contract applies.
        _delete_queued_source(cc, source)


def poll_blob() -> None:
    if not _blob_consumption_allowed("landing-container polling"):
        return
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
                # Reclaim space from zips the archiver has finished with.
                _drain_archived_sources(cc)
                if blobs:
                    futs = []
                    for source in blobs:
                        if _stop_poll.is_set():
                            break  # graceful: stop taking new work, let in-flight finish
                        name, lm = source.name, source.last_modified
                        up_ms = int(lm.timestamp() * 1000) if lm else int(time.time() * 1000)
                        futs.append(pool.submit(
                            _process_zip,
                            cc,
                            name,
                            up_ms,
                            etag=source.etag,
                            version_id=source.version_id,
                        ))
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


_REBIN_RE = re.compile(r"^[A-Za-z]+\.([A-Za-z0-9]+)\.\w+\.(\d{4})(\d{2})(\d{2})_(\d{2})")


def _rebin_path(name: str) -> str | None:
    """<Y>/<M>/<D>/<H>/<sensor>/<name>, or None when the name is unparseable.

    Derived from the blob NAME, so no download is needed to decide where a zip
    belongs. An unparseable name is left in the root deliberately: guessing a
    bin would file audio under the wrong sensor or hour.
    """
    m = _REBIN_RE.match(name)
    if not m:
        return None
    dev, y, mo, d, h = m.groups()
    return f"{y}/{mo}/{d}/{h}/{dev}/{name}"


def _rebin(cc, source: "_QueuedSource") -> tuple["_QueuedSource", bool]:
    """Move one zip into its bin. Returns (source, moved).

    Server-side copy inside the account, so no bytes travel through this
    process. The original is deleted ONLY after the copy reports success and
    the sizes match, so a failure leaves a duplicate rather than a hole.
    """
    dest = _rebin_path(source.name)
    if dest is None:
        return source, False
    src_bc = cc.get_blob_client(source.name)
    dst_bc = cc.get_blob_client(dest)
    size = int(src_bc.get_blob_properties().size or 0)
    dst_bc.start_copy_from_url(src_bc.url)
    props = None
    for _ in range(120):
        props = dst_bc.get_blob_properties()
        status = (props.copy.status or "success").lower()
        if status == "success":
            break
        if status in ("failed", "aborted"):
            raise RuntimeError(f"rebin copy {status} for {source.name}")
        time.sleep(0.5)
    else:
        raise RuntimeError(f"rebin copy did not settle for {source.name}")
    if int(props.size or 0) != size:
        raise RuntimeError(f"rebin size mismatch for {source.name}")
    # Proof first, destruction second.
    _delete_source(cc, source.name, etag=source.etag, version_id=source.version_id)
    return _QueuedSource(dest, source.up_ms, str(props.etag or "").strip('"'), ""), True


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


@dataclass(frozen=True)
class _DeleteResult:
    settle: bool
    marker_releasable: bool

    def __bool__(self) -> bool:
        return self.settle


def _delete_source(
    cc, name: str, *, etag: str = "", version_id: str = ""
) -> _DeleteResult:
    """Delete only when the migration gate permits it.

    ``True`` means the caller may settle its queue work: either the exact source
    was deleted, or retention was intentionally selected. A real delete error
    returns ``False`` so queue work remains retryable.
    """
    if not SOURCE_DELETE_ENABLED:
        log.info("retaining landing source for Blob Finalizer: %s", name)
        return _DeleteResult(settle=True, marker_releasable=False)
    kwargs = {}
    # The two fences are ALTERNATIVES, not additive. Sending version_id while
    # deleting the current version of a blob is rejected outright with
    # OperationNotAllowedOnRootBlob -- 6,997 failures in five minutes on
    # 2026-08-11, which silently stopped every landing delete and let the root
    # grow without bound. Same defect fixed in blob_finalizer/recovery.py (#358).
    if etag:
        kwargs.update(etag=etag, match_condition=MatchConditions.IfNotModified)
    elif version_id:
        kwargs["version_id"] = version_id
    try:
        cc.delete_blob(name, **kwargs)
        return _DeleteResult(settle=True, marker_releasable=True)
    except (ResourceModifiedError, ResourceNotFoundError):
        # The queued generation is already absent. A same-name replacement is
        # left untouched and receives its own generation marker/job.
        return _DeleteResult(settle=True, marker_releasable=False)
    except Exception as exc:  # noqa: BLE001
        log.warning("delete %s failed: %s", name, exc)
        return _DeleteResult(settle=False, marker_releasable=False)



@dataclass(frozen=True)
class _ListedSource:
    """One generation observed by the landing-container listing."""

    name: str
    last_modified: datetime | None
    etag: str
    version_id: str


ARCHIVED_SOURCES_KEY = os.environ.get("RECV_ARCHIVED_SOURCES_KEY", "gov:archived_sources")
ARCHIVED_DRAIN_BATCH = int(os.environ.get("RECV_ARCHIVED_DRAIN_BATCH", "500"))


def _drain_archived_sources(cc) -> int:
    """Delete binned zips the archiver has reported as durably archived.

    The archiver cannot reach the landing container, so it publishes names to a
    Redis list and this drains them. Order of operations matters: the name is
    only published AFTER the archive commit, so anything here is already safe to
    remove. Deleting an already-deleted blob is a no-op, which makes a redelivery
    harmless.

    A failed delete is REQUEUED rather than dropped, so a transient blob fault
    cannot orphan a zip. gov_receiver/stillage.py remains the backstop for
    anything that never gets a name published at all (an operator rebuild, or
    a Redis outage during a requeue).
    """
    deleted = 0
    for _ in range(ARCHIVED_DRAIN_BATCH):
        try:
            raw = _r.lpop(ARCHIVED_SOURCES_KEY)
        except Exception:  # noqa: BLE001 - Redis blip; try again next poll
            break
        if not raw:
            break
        name = raw.decode() if isinstance(raw, bytes) else str(raw)
        try:
            cc.delete_blob(name)
            deleted += 1
        except Exception as e:  # noqa: BLE001 - already gone, or a transient fault
            if "BlobNotFound" in str(e):
                continue          # already deleted; nothing to remember
            # The name was already LPOPped, so simply logging here ORPHANS the
            # zip: nothing revisits a binned prefix, and the dispatcher lists
            # only the container root, so no later pass would ever see it again.
            # Push it back and let the next drain retry. Re-delivery is harmless
            # because deleting an already-deleted blob is a no-op.
            log.warning("archived-source delete failed for %s: %s; requeued", name, e)
            try:
                _r.rpush(ARCHIVED_SOURCES_KEY, name.encode())
            except Exception:  # noqa: BLE001 - Redis down; stillage.py is the backstop
                log.warning("could not requeue %s; left for stillage", name)
    if deleted:
        _stat(incr={"archived_sources_deleted": deleted})
    return deleted


def _list_root_zips(cc) -> list[_ListedSource]:
    """Shallow-list ONLY root-level *.zip blobs. Azure listing is prefix-
    inclusive, so a flat list_blobs() enumerates the whole container — including
    the tens of thousands of retained held/ zips — turning a "cheap" pass into a
    multi-page, tens-of-seconds crawl (2026-07-16: 27.7k held/ blobs pushed
    discovery latency to ~28 s and produced the sawtooth backlog). The '/'
    delimiter makes the service return held// failed/ as single prefix stubs
    instead of their contents."""
    from azure.storage.blob import BlobPrefix
    out = []
    # Ask the service for at most one batch. Without this the SDK pulls pages of
    # ~5000 and we would throw most of it away -- paying the transfer to ignore it.
    walk = (cc.walk_blobs(delimiter="/", results_per_page=LIST_LIMIT)
            if LIST_LIMIT else cc.walk_blobs(delimiter="/"))
    for b in walk:
        if isinstance(b, BlobPrefix):
            continue                      # held/, failed/ — skipped server-side
        if b.name.lower().endswith(".zip"):
            out.append(_ListedSource(
                name=b.name,
                last_modified=b.last_modified,
                etag=str(getattr(b, "etag", "") or ""),
                version_id=str(getattr(b, "version_id", "") or ""),
            ))
            # STOP EARLY. Draining every page made a pass cost O(root), which is
            # why discovery collapsed once the root held tens of thousands of
            # blobs. Re-binning moves processed zips out of the root, so the
            # remainder is unprocessed by definition and any page of it is valid
            # work -- there is nothing to be fair about and nothing to sort.
            if LIST_LIMIT and len(out) >= LIST_LIMIT:
                return out
    # Only a complete listing can be ordered by upload time; a bounded one
    # cannot, and does not need to be.
    if not LIST_LIMIT:
        out.sort(key=lambda source: (
            source.last_modified or datetime.min.replace(tzinfo=timezone.utc),
            source.name,
        ))
    return out


def _source_marker(source: _ListedSource) -> bytes:
    """Redis marker scoped to an immutable blob generation, not just its name."""

    material = "\0".join((
        "blob-generation-v1", source.name, source.etag, source.version_id,
    )).encode()
    return f"gov:enq:{hashlib.sha256(material).hexdigest()}".encode()


@dataclass(frozen=True)
class _QueuedSource:
    """One exact source generation carried by a queue message."""

    name: str
    up_ms: int
    etag: str = ""
    version_id: str = ""

    @property
    def marker(self) -> bytes | None:
        if not self.etag and not self.version_id:
            return None
        return _source_marker(_ListedSource(
            name=self.name,
            last_modified=None,
            etag=self.etag,
            version_id=self.version_id,
        ))


def _enqueue_source(qc, source: _ListedSource) -> bool:
    """Enqueue an immutable source once; roll back the marker if send fails."""

    if not _blob_consumption_allowed("source enqueue"):
        return False
    if not source.etag and not source.version_id:
        raise ValueError(
            f"listing for {source.name!r} has no ETag or version ID; refusing mutable job"
        )
    # NO enqueue-once marker. It existed to stop a re-listed blob being enqueued
    # twice, but it also refused to re-enqueue anything seen in the last
    # ENQ_MARK_TTL_S (7 days) -- so a job lost from the queue (drained, purged,
    # expired) could not be recovered until the marker aged out, silently
    # stranding old data. Re-binning removes the need for it: a processed zip
    # moves out of the flat root, so a shallow root listing only ever returns
    # work that has not been done. Duplicate enqueue is now self-limiting, and a
    # duplicate that does slip through finds the blob already moved and is a
    # no-op.
    up_ms = (
        int(source.last_modified.timestamp() * 1000)
        if source.last_modified else int(time.time() * 1000)
    )
    try:
        qc.send_message(jsonlib.dumps({
            "blob": source.name,
            "up_ms": up_ms,
            "etag": source.etag,
            "version_id": source.version_id,
        }))
    except Exception:
        raise
    return True

def dispatch_loop() -> None:
    """ONE replica: list the container, enqueue each new blob name exactly once.
    No download, no processing — a list pass is milliseconds, so discovery
    latency is ~POLL_S while the heavy work scales horizontally in workers."""
    if not _blob_consumption_allowed("landing-container dispatch"):
        return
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
            for source in blobs:
                if _stop_poll.is_set():
                    break
                # The marker and queue payload both identify the exact generation.
                # A replacement under the same name therefore gets its own job.
                if _enqueue_source(qc, source):
                    enq += 1
            if enq:
                log.info("dispatcher: enqueued %d new blob(s)", enq)
            # Delete the landing zips the archiver has proven durable. This ran
            # only in poll_blob(), which production does not use (RECV_MODE is
            # dispatch/worker) -- so nothing consumed the signal and the binned
            # prefix grew without bound. The dispatcher is the right owner: it is
            # the singleton, and a delete is cheap next to its listing pass.
            deleted = _drain_archived_sources(cc)
            if deleted:
                log.info("dispatcher: deleted %d archived landing zip(s)", deleted)
        except Exception as e:  # noqa: BLE001
            log.warning("dispatch error: %s", e)
        _stop_poll.wait(POLL_S)
    log.info("dispatcher stopped (SIGTERM)")


def _msg_blob(content) -> _QueuedSource:
    """Queue message -> exact source generation. Accepts dispatcher JSON, a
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
            return _QueuedSource(
                str(j["blob"]),
                int(j.get("up_ms") or now_ms),
                str(j.get("etag") or ""),
                str(j.get("version_id") or ""),
            )
        data = j.get("data") or {}
        url = data.get("url") or ""
        if url and f"/{CONTAINER}/" in url:  # Event Grid BlobCreated
            path = unquote(urlsplit(url).path)
            return _QueuedSource(
                path.split(f"/{CONTAINER}/", 1)[1],
                now_ms,
                str(data.get("eTag") or data.get("etag") or ""),
                str(data.get("versionId") or data.get("version_id") or ""),
            )
    return _QueuedSource(text, now_ms)


def _ack_message(qc, msg, source: _QueuedSource, *, release_marker: bool) -> None:
    """ACK first; only then release the exact successfully consumed marker."""

    qc.delete_message(msg)
    if release_marker and source.marker is not None:
        _r.delete(source.marker)


def _download_queued_source(cc, source: _QueuedSource) -> tuple[bytes, _QueuedSource]:
    """Download one generation and bind legacy name-only work to its response.

    Old queue messages contain only a blob name. Azure's downloader properties
    identify the generation that supplied the bytes; carrying that ETag/version
    into the subsequent delete prevents a same-name replacement from being
    removed after the old bytes have already been processed.
    """
    kwargs = {}
    if source.etag:
        kwargs.update(
            etag=source.etag,
            match_condition=MatchConditions.IfNotModified,
        )
    if source.version_id:
        kwargs["version_id"] = source.version_id
    downloader = cc.download_blob(source.name, **kwargs)
    data = downloader.readall()
    properties = getattr(downloader, "properties", None)

    def property_value(*names: str) -> str:
        for key in names:
            if isinstance(properties, dict):
                value = properties.get(key)
            else:
                value = getattr(properties, key, None)
            if value:
                return str(value)
        return ""

    return data, _QueuedSource(
        name=source.name,
        up_ms=source.up_ms,
        etag=source.etag or property_value("etag", "eTag"),
        version_id=source.version_id or property_value("version_id", "versionId"),
    )


def _delete_queued_source(cc, source: _QueuedSource) -> _DeleteResult:
    """Generation-fenced queue deletion; retention mode performs no delete."""
    if SOURCE_DELETE_ENABLED and not source.etag and not source.version_id:
        log.error(
            "refusing unfenced landing delete for %s: download returned no generation",
            source.name,
        )
        return _DeleteResult(settle=False, marker_releasable=False)
    return _delete_source(
        cc, source.name, etag=source.etag, version_id=source.version_id
    )


def _work_one(qc, cc, msg) -> None:
    """Process one queue message: download -> handle -> delete blob -> ack.
    Retries ride the visibility timeout; repeated failures park the blob under
    failed/ (never destroy a packet a bug couldn't process)."""
    if not _blob_consumption_allowed("queue message processing"):
        return
    message_source = _msg_blob(msg.content)
    source = message_source
    name, up_ms = source.name, source.up_ms
    if not name or not name.lower().endswith(".zip") or name.startswith("failed/"):
        _ack_message(qc, msg, source, release_marker=False)
        return
    if (msg.dequeue_count or 0) > MAX_DEQUEUE:
        try:  # poison: park what's left, then drop the message
            data, source = _download_queued_source(cc, source)
            _park_quarantine(name, data)
            delete_result = _delete_queued_source(cc, source)
            if not delete_result:
                return
            log.error("POISON %s after %d attempts — parked in quarantine/",
                      name, msg.dequeue_count)
            _stat(mapping={"last_fail_ms": int(time.time() * 1000),
                           "last_fail_blob": name}, incr={"zips_failed": 1})
        except (ResourceModifiedError, ResourceNotFoundError):
            _ack_message(qc, msg, message_source, release_marker=False)
            return
        except Exception as exc:  # noqa: BLE001 — retain work for retry
            log.error("poison quarantine failed for %s — retry: %s", name, exc)
            return
        _ack_message(
            qc, msg, message_source,
            release_marker=delete_result.marker_releasable,
        )
        return
    rebinned = False
    if REBIN_ENABLED:
        try:
            source, rebinned = _rebin(cc, source)
        except (ResourceModifiedError, ResourceNotFoundError):
            _ack_message(qc, msg, message_source, release_marker=False)
            return
        except Exception as e:  # noqa: BLE001 — retry via visibility timeout
            log.warning("rebin %s failed: %s — retry after visibility", name, e)
            return
    try:
        data, source = _download_queued_source(cc, source)
    except (ResourceModifiedError, ResourceNotFoundError):
        # A peer consumed this exact generation or the name now identifies a
        # replacement. The replacement has its own marker and remains intact.
        _ack_message(qc, msg, message_source, release_marker=False)
        return
    except Exception as e:  # noqa: BLE001 — transient: retry via visibility timeout
        log.warning("download %s failed: %s — retry after visibility", source.name, e)
        return
    try:
        handle(data, "QUE", "gov", "gov-queue", up_ms,
               source_blob=source.name if rebinned else "")
    except Exception as e:  # noqa: BLE001
        try:
            _park_quarantine(name, data)
            delete_result = _delete_queued_source(cc, source)
            if not delete_result:
                return
            log.error("zip %s FAILED (%s) — parked in quarantine/, not ingested", name, e)
            _stat(mapping={"last_fail_ms": int(time.time() * 1000),
                           "last_fail_blob": name}, incr={"zips_failed": 1})
            _ack_message(
                qc, msg, message_source,
                release_marker=delete_result.marker_releasable,
            )
        except Exception:  # noqa: BLE001 — quarantine failed too: retry via visibility
            log.error("zip %s failed AND quarantine failed — retry after visibility", name)
        return
    if rebinned:
        # Retained in its bin; the archiver signals when it may be deleted.
        _ack_message(qc, msg, message_source, release_marker=False)
        return
    delete_result = _delete_queued_source(cc, source)
    if delete_result:
        _ack_message(
            qc, msg, message_source,
            release_marker=delete_result.marker_releasable,
        )


def worker_loop() -> None:
    """KEDA-scaled replicas: drain the queue concurrently. Visibility timeouts
    make multi-replica dequeue safe — a message is owned or it isn't."""
    if not _blob_consumption_allowed("queue worker dequeue"):
        return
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
        if POLL_ENABLED and BLOB_CONSUME_ENABLED:
            target = dispatch_loop if MODE == "dispatch" else poll_blob
            bg_thread = threading.Thread(target=target, daemon=True)
            bg_thread.start()
        else:
            log.warning("SAS/blob consumer DISABLED — *.zip blobs "
                        "will accumulate in %s/%s for inspection; DIRECT path still serves",
                        ACCOUNT, CONTAINER)
        serve_http()                     # blocks until SIGTERM shuts it down
        if bg_thread is not None:
            bg_thread.join(timeout=25)   # let the loop finish its in-flight pass
