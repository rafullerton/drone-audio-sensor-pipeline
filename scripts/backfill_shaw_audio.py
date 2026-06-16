#!/usr/bin/env python3
"""Re-backfill clicky Shaw archive audio from QST's CLEAN /api/v1/audio.

Background: until 2026-06-16 the Shaw bridge pulled audio from QST's INTERNAL
``/api/stream/audio`` endpoint, which streams FRAMED data (binary frame headers +
JSON metadata interleaved with PCM). Decoding that as raw PCM leaked the header
bytes in as full-scale sample spikes -> audible clicks / vertical lines. Every
archived ``prod/ARGOS-SHAW-*`` FLAC written before the fix carries those clicks.

This tool re-pulls each affected hour from QST's EXTERNAL ``/api/v1/audio`` (clean
RIFF/WAVE), re-encodes the hourly FLAC, and OVERWRITES the blob at tier **Cool**
(never Archive — uploading replaces the blob with no rehydration). It refreshes
the Cosmos ``audio_catalog`` doc (path unchanged; tier/size/written_at updated)
and the blob index tags. April ``daily.flac`` blobs are expanded into 24 hourly
blobs and the daily original deleted.

Idempotent + resumable: each re-pulled blob is stamped metadata
``backfilled=<MARK>``; already-stamped blobs are skipped, so a container restart
resumes rather than redoing. Tier order: Hot -> Cool -> Archive. Paced to stay
clear of the live bridge's share of QST.

Audio source (BACKFILL_AUDIO_SOURCE): ``gcp`` (default) reads the source of
truth straight from GCP — BigQuery (detections_tak) for the clip rows + GCS for
the WAVs — and stitches them locally (see scripts/gcp_audio.py). This keeps the
shared GCP QST VM out of a months-long, N-replica re-backfill that otherwise
pins its CPU and starves live analysts. ``qst`` is the fallback path through
QST's ``/api/v1/audio``. Both produce the same gap-filled hourly audio.

Config via env:
  BACKFILL_AUDIO_SOURCE=gcp           gcp (BigQuery+GCS, default) | qst (/api/v1/audio)
  GCP (BACKFILL_AUDIO_SOURCE=gcp): GOOGLE_APPLICATION_CREDENTIALS (SA key; BigQuery
    read + Storage objectViewer on argos-487318), [GCP_BQ_TABLE GCP_AUDIO_BUCKET GCP_BQ_LOCATION]
  QST (BACKFILL_AUDIO_SOURCE=qst): QST_KC_URL QST_REALM QST_CLIENT_ID QST_CLIENT_SECRET QST_API_BASE [QST_CHANNEL=Scell]
  BLOB_CONNECTION_STRING
  ARCHIVER_CATALOG_COSMOS_ENDPOINT / _DATABASE / _CONTAINER  (+ AZURE_CLIENT_ID)   [catalog; optional]
  BACKFILL_CUTOFF=2026-06-16T01:00Z   BACKFILL_TIERS=Hot,Cool,Archive
  BACKFILL_LIMIT=0  BACKFILL_WINDOW_SECONDS=600  BACKFILL_PACE=1.0
  BACKFILL_STATION=   BACKFILL_DRY_RUN=0   BACKFILL_UPDATE_CATALOG=1
"""
from __future__ import annotations

import io
import json
import logging
import os
import random
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import numpy as np
import soundfile as sf
import urllib.error
import urllib.parse
import urllib.request

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("shaw-backfill")

PREFIX = "prod/ARGOS-SHAW-"
DEV_PREFIX = "ARGOS-SHAW-"
ORIGIN = "argos"
SITE = "Shaw"
TARGET_FS = 8000
MARK = "cleanwav-v1"
TIER_ORDER = {"hot": 0, "cool": 1, "archive": 2}


def env(k, d=None):
    return os.environ.get(k, d)


def envb(k, d=False):
    return os.environ.get(k, "1" if d else "0").lower() in ("1", "true", "yes")


# ---- QST client (clean /api/v1/audio) ---------------------------------------
class Qst:
    def __init__(self):
        self.kc = os.environ["QST_KC_URL"]; self.realm = os.environ["QST_REALM"]
        self.cid = os.environ["QST_CLIENT_ID"]; self.sec = os.environ["QST_CLIENT_SECRET"]
        self.api = os.environ["QST_API_BASE"]; self.channel = env("QST_CHANNEL", "Scell")
        self._tok = ""; self._exp = 0.0; self._src = ""; self._lock = threading.RLock()

    def _token(self):
        with self._lock:
            if self._tok and time.time() < self._exp - 60:
                return self._tok
            return self._token_locked()

    def _token_locked(self):
        if self._tok and time.time() < self._exp - 60:
            return self._tok
        url = f"{self.kc}/realms/{self.realm}/protocol/openid-connect/token"
        data = urllib.parse.urlencode({"grant_type": "client_credentials",
                                       "client_id": self.cid, "client_secret": self.sec}).encode()
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30) as r:
            body = json.load(r)
        self._tok = body["access_token"]; self._exp = time.time() + float(body.get("expires_in", 36000))
        return self._tok

    def _get(self, path, query=None):
        url = self.api + path + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._token()}"})
        return urllib.request.urlopen(req, timeout=120)

    def source_id(self):
        if self._src:
            return self._src
        with self._lock:
            if self._src:
                return self._src
            for s in json.load(self._get("/api/inventory/sources")):
                if s.get("source_type") == "bigquery":
                    self._src = s["id"]; break
            if not self._src:
                raise RuntimeError("no bigquery source")
            return self._src

    @staticmethod
    def _iso(d):
        return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def _fetch(self, station, start, end):
        q = {"station": station, "channel": self.channel, "start_time": self._iso(start),
             "end_time": self._iso(end), "source_id": self.source_id()}
        try:
            raw = self._get("/api/v1/audio", q).read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return np.zeros(0, dtype=np.int16)
            raise
        if not raw:
            return np.zeros(0, dtype=np.int16)
        with wave.open(io.BytesIO(raw), "rb") as wf:   # raises if not WAV -> never raw-PCM fallback
            nch, width = wf.getnchannels(), wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())
        if width != 2:
            raise RuntimeError(f"sample width {width}")
        pcm = np.frombuffer(frames, dtype="<i2")
        if nch > 1:
            pcm = pcm.reshape(-1, nch).mean(axis=1).round().astype(np.int16)
        return pcm

    def fetch_hour(self, station, hour_start, window_s):
        segs, t, end = [], hour_start, hour_start + timedelta(hours=1)
        while t < end:
            w_end = min(t + timedelta(seconds=window_s), end)
            pcm = self._fetch(station, t, w_end)
            if len(pcm):
                segs.append(pcm)
            t = w_end
        return np.concatenate(segs) if segs else np.zeros(0, dtype=np.int16)


def spikes(pcm):
    if not len(pcm):
        return 0
    x = pcm.astype(np.float32) / 32768.0
    return int((np.abs(x) > 0.9).sum())


def encode_flac(pcm):
    buf = io.BytesIO()
    sf.write(buf, pcm.astype(np.int16), TARGET_FS, format="FLAC", subtype="PCM_16")
    return buf.getvalue()


def main():
    # Audio source: read the source of truth directly from GCP (BigQuery + GCS),
    # or fall back to QST's /api/v1/audio. Direct read keeps the shared GCP QST
    # VM out of a months-long, N-replica re-backfill. Both expose fetch_hour().
    if env("BACKFILL_AUDIO_SOURCE", "gcp").lower() == "qst":
        audio = Qst()
        src_tag = "qst-v1-audio"
        log.info("audio source: QST /api/v1/audio (%s)", audio.api)
    else:
        from gcp_audio import Gcp
        audio = Gcp()
        src_tag = "gcp-bq-gcs"
        log.info("audio source: GCP direct (bq=%s bucket=%s)", audio.table, audio.bucket_name)
    from azure.storage.blob import ContainerClient, StandardBlobTier, ContentSettings
    from azure.core.exceptions import ResourceNotFoundError
    cc = ContainerClient.from_connection_string(os.environ["BLOB_CONNECTION_STRING"], container_name="audio")

    catalog = None
    if envb("BACKFILL_UPDATE_CATALOG", True) and env("ARCHIVER_CATALOG_COSMOS_ENDPOINT"):
        from azure.cosmos import CosmosClient
        from azure.identity import DefaultAzureCredential
        cred = DefaultAzureCredential()
        client = CosmosClient(env("ARCHIVER_CATALOG_COSMOS_ENDPOINT"), credential=cred)
        catalog = client.get_database_client(env("ARCHIVER_CATALOG_COSMOS_DATABASE", "drone")) \
            .get_container_client(env("ARCHIVER_CATALOG_COSMOS_CONTAINER", "audio_catalog"))
        log.info("catalog updates ON (%s)", env("ARCHIVER_CATALOG_COSMOS_CONTAINER", "audio_catalog"))

    cutoff = datetime.fromisoformat(env("BACKFILL_CUTOFF", "2026-06-16T01:00Z").replace("Z", "+00:00"))
    tiers = {t.strip().lower() for t in env("BACKFILL_TIERS", "Hot,Cool,Archive").split(",")}
    limit = int(env("BACKFILL_LIMIT", "0"))
    window_s = int(env("BACKFILL_WINDOW_SECONDS", "600"))
    pace = float(env("BACKFILL_PACE", "1.0"))
    dry = envb("BACKFILL_DRY_RUN", False)
    station_filter = env("BACKFILL_STATION", "")
    concurrency = int(env("BACKFILL_CONCURRENCY", "4"))  # QST is shared/prod — keep modest

    # enumerate targets: (tier, device, hour_start, daily_src_or_None, out_name)
    targets, daily_seen = [], set()
    pref = PREFIX + (station_filter + "/" if station_filter else "")
    for b in cc.list_blobs(name_starts_with=pref, include=["metadata"]):
        if not b.name.endswith(".flac"):
            continue
        tier = str(b.blob_tier).lower()
        if tier not in tiers:
            continue
        if (b.metadata or {}).get("backfilled") == MARK:
            continue
        parts = b.name.split("/")
        dev = parts[1]
        tail = "/".join(parts[2:]).rsplit(".flac", 1)[0]
        if tail.endswith("daily"):
            day = datetime.strptime(tail.rsplit("/", 1)[0], "%Y/%m/%d").replace(tzinfo=timezone.utc)
            for h in range(24):
                hs = day + timedelta(hours=h)
                if hs <= cutoff:
                    targets.append((tier, dev, hs, b.name, f"prod/{dev}/{hs:%Y/%m/%d/%H}.flac"))
        else:
            hs = datetime.strptime(tail, "%Y/%m/%d/%H").replace(tzinfo=timezone.utc)
            if hs <= cutoff:
                targets.append((tier, dev, hs, None, b.name))

    targets.sort(key=lambda t: (TIER_ORDER.get(t[0], 9), t[1], t[2]))
    # Multi-replica coverage WITHOUT a replica index: shuffle per-replica order so
    # N replicas spread across the work, and a per-target pre-check (below) skips
    # anything another replica already stamped. Near-disjoint, fully covered.
    if envb("BACKFILL_SHUFFLE", False):
        random.shuffle(targets)
    log.info("targets: %d hourly slots (tiers=%s cutoff=%s dry=%s shuffle=%s)",
             len(targets), sorted(tiers), cutoff, dry, envb("BACKFILL_SHUFFLE", False))

    if limit:
        targets = targets[:limit]
    daily_total = {}
    for _, _, _, daily_src, _ in targets:
        if daily_src:
            daily_total[daily_src] = daily_total.get(daily_src, 0) + 1

    stats = {"ok": 0, "empty": 0, "fail": 0, "n": 0}
    dailies_done = {}
    lock = threading.Lock()
    total = len(targets)

    def work(target):
        tier, dev, hs, daily_src, out_name = target
        station = dev[len(DEV_PREFIX):]
        # Pre-check: another replica may have already done this hour since we
        # enumerated. Cheap HEAD vs a ~27s QST pull. (New hourly blobs from a
        # daily expansion 404 here -> not done -> proceed.)
        if not dry:
            try:
                props = cc.get_blob_client(out_name).get_blob_properties()
                if (props.metadata or {}).get("backfilled") == MARK:
                    with lock:
                        stats["n"] += 1
                    return
            except ResourceNotFoundError:
                pass
            except Exception:
                pass
        try:
            pcm = audio.fetch_hour(station, hs, window_s)
        except Exception as e:
            with lock:
                stats["fail"] += 1
            log.warning("[pull-fail] %s: %s: %s", out_name, type(e).__name__, e)
            return
        if not len(pcm):
            with lock:
                stats["empty"] += 1
            log.info("[empty] %s: QST has no audio", out_name)
        else:
            dur = len(pcm) / TARGET_FS
            flac = encode_flac(pcm)
            if dry:
                log.info("[dry] %s tier=%s %.1fmin %.1fMB spikes=%d", out_name, tier, dur/60, len(flac)/1e6, spikes(pcm))
            else:
                day = f"{hs:%Y/%m/%d}"
                cc.upload_blob(name=out_name, data=flac, overwrite=True,
                               standard_blob_tier=StandardBlobTier.COOL,
                               content_settings=ContentSettings(content_type="audio/flac"),
                               metadata={"backfilled": MARK, "src": src_tag},
                               tags={"origin": ORIGIN, "device": dev, "day": day, "site": SITE})
                if catalog is not None:
                    doc_id = out_name.translate({ord(c): "_" for c in "/\\?#"})
                    hour = f"{hs:%Y/%m/%d/%H}"
                    try:
                        catalog.upsert_item({
                            "id": doc_id, "device_id": dev, "origin": ORIGIN, "site": SITE,
                            "hour": hour, "hour_key": hour.replace("/", ""), "blob_path": out_name,
                            "size_bytes": len(flac), "sample_rate": TARGET_FS, "duration_s": round(dur, 1),
                            "burst_count": None,
                            "first_captured_ms": int(hs.timestamp() * 1000),
                            "last_captured_ms": int((hs + timedelta(hours=1)).timestamp() * 1000),
                            "tier_at_write": "Cool", "tier": "Cool",
                            "written_at_ms": int(time.time() * 1000),
                        })
                    except Exception as e:
                        log.warning("[catalog-fail] %s: %s", out_name, e)
                log.info("%s tier=%s->Cool %.1fmin %.1fMB spikes=%d", out_name, tier, dur/60, len(flac)/1e6, spikes(pcm))
            with lock:
                stats["ok"] += 1
        if daily_src and not dry:
            with lock:
                dailies_done[daily_src] = dailies_done.get(daily_src, 0) + 1
                done_all = dailies_done[daily_src] >= daily_total.get(daily_src, 0)
            if done_all:
                try:
                    cc.delete_blob(daily_src)
                    log.info("deleted superseded daily blob: %s", daily_src)
                except Exception as e:
                    log.warning("[daily-del-fail] %s: %s", daily_src, e)
        with lock:
            stats["n"] += 1
            if stats["n"] % 50 == 0:
                log.info("progress: %d/%d (%d ok, %d empty, %d fail)",
                         stats["n"], total, stats["ok"], stats["empty"], stats["fail"])
        if pace:
            time.sleep(pace)

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as ex:
        futs = [ex.submit(work, t) for t in targets]
        for f in as_completed(futs):
            f.result()  # surface unexpected exceptions

    log.info("DONE: %d written, %d empty-from-source, %d pull-fail (of %d)",
             stats["ok"], stats["empty"], stats["fail"], total)


if __name__ == "__main__":
    main()
