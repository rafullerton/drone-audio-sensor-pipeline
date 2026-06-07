#!/usr/bin/env python3
"""Migrate ONE (station, day[, hour]) unit of Argos audio GCP -> Azure.

For the unit it: lists the source 8 kHz WAV clips in the ENSCO GCS bucket,
concatenates them in capture order, encodes ONE FLAC segment, uploads it to the
Azure Blob archive at the same scheme the live archiver uses (prod/ FLAC + blob
index tags + a manifests/ sidecar + a Cosmos audio_catalog doc).

Idempotent: if the catalog already has this segment it is skipped (so the run is
resumable and safe to re-run), unless --force.

Auth (env):
  GCS:    Application Default Credentials, or GOOGLE_APPLICATION_CREDENTIALS=<sa.json>
  Azure:  ARCHIVE_BLOB_CONNECTION_STRING   (account key / SAS)
  Cosmos: ARCHIVE_COSMOS_ENDPOINT + ARCHIVE_COSMOS_KEY

Config (env, with defaults):
  SRC_BUCKET=aftac-argos-dataflow-unzipped   SRC_PREFIX=ensco/SH
  AZ_CONTAINER=audio   AZ_PREFIX=prod   MANIFEST_PREFIX=manifests
  COSMOS_DB=drone   COSMOS_CONTAINER=audio_catalog
  SEGMENT=daily|hourly   FLAC_TIER=Cool|Cold|Archive|Hot   FLAC_LEVEL=8
  DEVICE_PREFIX=ARGOS-SHAW-   SITE_TEMPLATE="ARGOS - Shaw AFB / Sumter SC cluster, sensor {station}"
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
import sys

import numpy as np
import soundfile as sf
from azure.storage.blob import BlobServiceClient, StandardBlobTier
from azure.cosmos import CosmosClient
from google.cloud import storage as gcs

# ---------- config ----------
SRC_BUCKET = os.environ.get("SRC_BUCKET", "aftac-argos-dataflow-unzipped")
SRC_PREFIX = os.environ.get("SRC_PREFIX", "ensco/SH").rstrip("/")
AZ_CONTAINER = os.environ.get("AZ_CONTAINER", "audio")
AZ_PREFIX = os.environ.get("AZ_PREFIX", "prod").strip("/")
MANIFEST_PREFIX = os.environ.get("MANIFEST_PREFIX", "manifests").strip("/")
COSMOS_DB = os.environ.get("COSMOS_DB", "drone")
COSMOS_CONTAINER = os.environ.get("COSMOS_CONTAINER", "audio_catalog")
SEGMENT = os.environ.get("SEGMENT", "daily")
FLAC_TIER = os.environ.get("FLAC_TIER", "Cool")
FLAC_LEVEL = int(os.environ.get("FLAC_LEVEL", "8"))
DEVICE_PREFIX = os.environ.get("DEVICE_PREFIX", "ARGOS-SHAW-")
SITE_TEMPLATE = os.environ.get(
    "SITE_TEMPLATE", "ARGOS - Shaw AFB / Sumter SC cluster, sensor {station}"
)
ORIGIN = os.environ.get("ORIGIN", "argos")

_TIERS = {"hot": StandardBlobTier.HOT, "cool": StandardBlobTier.COOL,
          "cold": StandardBlobTier.COLD, "archive": StandardBlobTier.ARCHIVE}
_TAG = re.compile(r"[^A-Za-z0-9 +\-./:=_]")
_TS = re.compile(r"\.Scell\.(\d{8}_\d{6})")


def tagval(v: str) -> str:
    return _TAG.sub("_", str(v))[:256]


def ts_ms_from_name(name: str) -> int | None:
    m = _TS.search(name)
    if not m:
        return None
    t = dt.datetime.strptime(m.group(1), "%Y%m%d_%H%M%S").replace(tzinfo=dt.timezone.utc)
    return int(t.timestamp() * 1000)


# ---------- clients (lazily reused across many invocations is the orchestrator's
# job; here each process builds its own — fine for parallel xargs workers) ----------
def clients():
    g = gcs.Client()
    bsc = BlobServiceClient.from_connection_string(os.environ["ARCHIVE_BLOB_CONNECTION_STRING"])
    cat = (CosmosClient(os.environ["ARCHIVE_COSMOS_ENDPOINT"],
                        credential=os.environ["ARCHIVE_COSMOS_KEY"])
           .get_database_client(COSMOS_DB).get_container_client(COSMOS_CONTAINER))
    return g, bsc.get_container_client(AZ_CONTAINER), cat


def migrate(station: str, date: str, hour: str | None, force: bool) -> str:
    g, cont, cat = clients()
    device_id = f"{DEVICE_PREFIX}{station}"
    # segment id / blob path
    if hour is not None:
        seg = hour
        src_dir = f"{SRC_PREFIX}/{station}/{date}/{hour}/"
        seg_path = f"{date}/{hour}"
    else:
        seg = "daily"
        src_dir = f"{SRC_PREFIX}/{station}/{date}/"
        seg_path = f"{date}/daily"
    blob_name = f"{AZ_PREFIX}/{device_id}/{seg_path}.flac"
    blob_path = f"{AZ_CONTAINER}/{blob_name}"
    doc_id = blob_path.translate({ord(c): "_" for c in "/\\?#"})

    # idempotency / "don't resend what I already have": skip if the catalog
    # already covers this slice — keyed on hour_key prefix, so a DAILY unit is
    # skipped when EITHER a prior daily backfill OR the live archiver's HOURLY
    # blobs (hour_key=YYYYMMDDHH startswith YYYYMMDD) are present. Single-
    # partition (device_id) count query — cheap. --force overrides.
    skip_key = date.replace("/", "") + ("" if hour is None else hour)
    if not force:
        n = list(cat.query_items(
            query="SELECT VALUE COUNT(1) FROM c WHERE c.device_id=@d AND STARTSWITH(c.hour_key,@k)",
            parameters=[{"name": "@d", "value": device_id}, {"name": "@k", "value": skip_key}],
            partition_key=device_id))
        if n and n[0] > 0:
            return f"SKIP {station} {seg_path} (already have {n[0]} doc(s) for {skip_key})"

    # list + download the unit's WAVs in capture order
    bucket = g.bucket(SRC_BUCKET)
    blobs = [b for b in bucket.list_blobs(prefix=src_dir) if b.name.endswith(".wav")]
    if not blobs:
        return f"EMPTY {station} {seg_path} (no clips)"
    blobs.sort(key=lambda b: b.name)

    # Dense Argos stations record ~continuously (~21k clips/day), so download the
    # unit's clips CONCURRENTLY — serial GETs of tens of thousands of 64 KB
    # objects is the dominant cost. Decode order is restored by index.
    from concurrent.futures import ThreadPoolExecutor
    dl_workers = int(os.environ.get("DOWNLOAD_THREADS", "32"))

    def _fetch(b):
        pcm, sr = sf.read(io.BytesIO(b.download_as_bytes()), dtype="int16")
        if pcm.ndim > 1:
            pcm = pcm[:, 0]
        return pcm, int(sr)

    with ThreadPoolExecutor(max_workers=dl_workers) as ex:
        decoded = list(ex.map(_fetch, blobs))
    pcm_parts, entries, sample_rate = [], [], 8000
    for b, (pcm, sr) in zip(blobs, decoded):
        sample_rate = sr
        pcm_parts.append(pcm)
        entries.append({"name": b.name.split("/")[-1],
                        "captured_ms": ts_ms_from_name(b.name),
                        "samples": int(len(pcm))})
    pcm = np.concatenate(pcm_parts) if pcm_parts else np.zeros(0, dtype=np.int16)

    buf = io.BytesIO()
    sf.write(buf, pcm, sample_rate, format="FLAC", subtype="PCM_16")
    sf_opts = {}
    try:  # soundfile >= 0.12 honors the level via 'compression_level'
        buf2 = io.BytesIO()
        sf.write(buf2, pcm, sample_rate, format="FLAC", subtype="PCM_16",
                 compression_level=FLAC_LEVEL / 8.0)
        if buf2.getbuffer().nbytes:
            buf = buf2
    except TypeError:
        pass
    flac = buf.getvalue()

    caps = [e["captured_ms"] for e in entries if e["captured_ms"] is not None]
    site = SITE_TEMPLATE.format(station=station)
    manifest = {
        "device_id": device_id, "origin": ORIGIN, "site": site,
        "hour": seg_path, "segment_kind": seg,
        "sample_rate": int(sample_rate),
        "clip_count": len(blobs), "total_samples": int(len(pcm)),
        "duration_s": round(len(pcm) / (sample_rate or 8000), 2),
        "first_captured_ms": min(caps) if caps else None,
        "last_captured_ms": max(caps) if caps else None,
        "hourly_flac_bytes": len(flac),
        "source": "argos-backfill", "src_bucket": SRC_BUCKET, "src_dir": src_dir,
        "clips": entries,
    }
    manifest_bytes = json.dumps(manifest, indent=2).encode()

    # upload FLAC (+ index tags) and manifest (online, never-archived prefix)
    tags = {"origin": tagval(ORIGIN), "device": tagval(device_id),
            "day": tagval(date), "site": tagval(site), "source": "argos-backfill"}
    cont.upload_blob(name=blob_name, data=flac, overwrite=True,
                     standard_blob_tier=_TIERS[FLAC_TIER.lower()], tags=tags)
    cont.upload_blob(name=f"{MANIFEST_PREFIX}/{blob_name[:-5]}.manifest.json",
                     data=manifest_bytes, overwrite=True,
                     standard_blob_tier=StandardBlobTier.COOL)

    # catalog doc (mirror the archiver's shape)
    hk = (date + ("" if hour is None else hour)).replace("/", "")
    doc = {
        "id": doc_id, "device_id": device_id, "origin": ORIGIN, "site": site,
        "hour": seg_path, "hour_key": hk, "segment_kind": seg,
        "blob_path": blob_path, "size_bytes": len(flac),
        "sample_rate": int(sample_rate), "duration_s": manifest["duration_s"],
        "clip_count": len(blobs), "burst_count": len(blobs),
        "first_captured_ms": manifest["first_captured_ms"],
        "last_captured_ms": manifest["last_captured_ms"],
        "tier_at_write": FLAC_TIER, "tier": FLAC_TIER,
        "written_at_ms": int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000),
        "source": "argos-backfill",
    }
    cat.upsert_item(doc)
    return (f"OK   {station} {seg_path}: {len(blobs)} clips -> {len(flac)} B FLAC "
            f"({manifest['duration_s']}s) tier={FLAC_TIER}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--station", required=True)
    p.add_argument("--date", required=True, help="YYYY/MM/DD")
    p.add_argument("--hour", help="HH (only if SEGMENT=hourly)")
    p.add_argument("--force", action="store_true")
    a = p.parse_args(argv)
    try:
        print(migrate(a.station, a.date, a.hour, a.force), flush=True)
    except Exception as e:  # surface unit failures without killing the fan-out
        print(f"FAIL {a.station} {a.date} {a.hour or ''}: {e}", file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
