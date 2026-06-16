"""Direct GCP audio reader for the Shaw backfill — BigQuery + GCS, no QST API.

The Shaw declick backfill (scripts/backfill_shaw_audio.py) re-pulls every archived
hour from QST's ``/api/v1/audio``. That endpoint just queries BigQuery for the
clip rows, downloads the source WAVs from GCS, and stitches them into a
continuous, gap-filled window. Running it across months of hours x N replicas
saturates the shared GCP QST VM's CPU and starves live analysts.

This module does the SAME work directly against the source of truth on GCP, so
the backfill never touches the QST VM:

  1. query ``argos-487318.argos.detections_tak`` for the clip rows overlapping
     the window (precise start_ts + GCS object path/name),
  2. download those WAV objects from ``aftac-argos-dataflow-unzipped``,
  3. stitch them into a wall-clock-aligned int16 window with QST's exact
     gap-fill / overlap-clip rules (``_stitch`` mirrors QST's _stream_audio).

``Gcp`` exposes the same ``fetch_hour(station, hour_start, window_s)`` contract
as the inline ``Qst`` client, so the backfill swaps one for the other.

Fail-closed: if a window has clip rows but none can be read from GCS, this RAISES
rather than returning silence — the backfill OVERWRITES blobs, so a silent
"successful" read would destroy a real archived hour. A raise is counted as a
pull-fail and the hour is skipped (matching QST's 502 behaviour).

Auth: standard Google ADC (``GOOGLE_APPLICATION_CREDENTIALS`` service-account
key, or workload identity) with BigQuery read + Storage objectViewer on the
Argos project.

Config via env (defaults match the live QST source):
  GCP_BQ_TABLE=argos-487318.argos.detections_tak
  GCP_AUDIO_BUCKET=aftac-argos-dataflow-unzipped
  GCP_BQ_LOCATION=US
  QST_CHANNEL=Scell                 (sensor_id filter; shared with the QST path)
"""
from __future__ import annotations

import io
import logging
import os
import wave
from datetime import datetime, timedelta

import numpy as np

log = logging.getLogger("shaw-backfill.gcp")

TARGET_FS = 8000
# PARSE_TIMESTAMP for the detections_tak space-separated, fractional-second
# timestamps (e.g. "2026-03-24 14:01:22.00000227"). Mirrors the QST schema
# adapter (bigquery_schema.py default_v1).
_TS = "PARSE_TIMESTAMP('%Y-%m-%d %H:%M:%E*S', {col})"


def _stitch(clips, win_start: datetime, sr: int, total_samples: int) -> np.ndarray:
    """Place decoded clips at their wall-clock offset in the window, zero-filling
    gaps and clipping overlaps (first-clip-wins). Pure mirror of QST's
    /api/v1/audio _stream_audio loop.

    clips: list of (start_ts: aware datetime, samples: int16 ndarray), ordered by
    start_ts. Returns an int16 array of exactly ``total_samples``.
    """
    out = np.zeros(max(0, total_samples), dtype=np.int16)
    cursor = 0
    for start_ts, samples in clips:
        if samples is None or len(samples) == 0:
            continue
        file_start = round((start_ts - win_start).total_seconds() * sr)
        file_end = file_start + len(samples)
        if file_end <= cursor:
            continue  # fully covered by an earlier clip
        if file_start > cursor:
            cursor = file_start  # gap before this clip stays zero-filled
        skip = max(0, cursor - file_start)  # drop already-covered / pre-window head
        seg = samples[skip:]
        remaining = total_samples - cursor
        if remaining <= 0:
            break
        if len(seg) > remaining:
            seg = seg[:remaining]  # clip to window boundary
        if len(seg) == 0:
            continue
        out[cursor:cursor + len(seg)] = seg
        cursor += len(seg)
        if cursor >= total_samples:
            break
    return out


def _decode_wav(raw: bytes):
    """Decode RIFF/WAVE bytes to (int16 mono ndarray, sample_rate)."""
    with wave.open(io.BytesIO(raw), "rb") as wf:
        sr, nch, width = wf.getframerate(), wf.getnchannels(), wf.getsampwidth()
        frames = wf.readframes(wf.getnframes())
    if width != 2:
        raise RuntimeError(f"sample width {width} (expected 16-bit PCM)")
    pcm = np.frombuffer(frames, dtype="<i2")
    if nch > 1:
        pcm = pcm.reshape(-1, nch)[:, 0].copy()  # first channel (matches QST)
    return pcm, sr


def _object_keys(path: str, name: str) -> list[str]:
    """GCS key candidates for a clip row. Mirrors the QST provider's
    _resolve_bucket_key_candidates (nested ``path/stem/name`` preferred, flat
    ``path/name`` fallback)."""
    path = (path or "").strip().rstrip("/")
    name = (name or "").strip()
    if not path:
        return []
    if not name:
        return [path]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    if path.endswith("/" + name) or path == name:
        primary = path
    elif stem and (path.endswith("/" + stem) or path == stem):
        primary = f"{path}/{name}"
    else:
        primary = f"{path}/{stem}/{name}" if stem else f"{path}/{name}"
    keys = [primary]
    flat = f"{path}/{name}"
    # Only add the flat fallback when primary was *constructed* (path was a
    # directory). If path already pointed at the file, primary == path and the
    # flat candidate would be bogus. Matches QST _resolve_bucket_key_candidates.
    if primary != path and flat != primary:
        keys.append(flat)
    return keys


class Gcp:
    """Reads Shaw audio straight from BigQuery + GCS. Drop-in for ``Qst``."""

    def __init__(self) -> None:
        self.table = os.environ.get("GCP_BQ_TABLE", "argos-487318.argos.detections_tak")
        self.bucket_name = os.environ.get("GCP_AUDIO_BUCKET", "aftac-argos-dataflow-unzipped")
        self.location = os.environ.get("GCP_BQ_LOCATION", "US")
        self.channel = os.environ.get("QST_CHANNEL", "Scell")
        self.project = self.table.split(".")[0]
        self._bq = None
        self._bucket = None

    # ---- lazy GCP clients (so the QST fallback path needs no google libs) ----
    def _bq_client(self):
        if self._bq is None:
            from google.cloud import bigquery
            self._bq = bigquery.Client(project=self.project)
        return self._bq

    def _gcs_bucket(self):
        if self._bucket is None:
            from google.cloud import storage
            self._bucket = storage.Client(project=self.project).bucket(self.bucket_name)
        return self._bucket

    # ---- BigQuery: clip rows overlapping [start, end) ----
    def _query_rows(self, station: str, start: datetime, end: datetime) -> list:
        from google.cloud import bigquery

        sql = f"""
        SELECT
            {_TS.format(col='start_time')} AS start_ts,
            sample_rate,
            data_file.path AS path,
            data_file.name AS name
        FROM `{self.table}`
        WHERE (LOWER(TRIM(modality)) = 'audio' OR modality IS NULL)
            AND device_id = @station
            AND sensor_id = @channel
            AND {_TS.format(col='end_time')} > @start_time
            AND {_TS.format(col='start_time')} < @end_time
        ORDER BY start_ts
        """
        params = [
            bigquery.ScalarQueryParameter("station", "STRING", station),
            bigquery.ScalarQueryParameter("channel", "STRING", self.channel),
            bigquery.ScalarQueryParameter("start_time", "TIMESTAMP", start),
            bigquery.ScalarQueryParameter("end_time", "TIMESTAMP", end),
        ]
        job = self._bq_client().query(
            sql,
            job_config=bigquery.QueryJobConfig(query_parameters=params),
            location=self.location,
        )
        return list(job.result())

    # ---- GCS: download + decode one clip ----
    def _download_decode(self, row):
        from google.api_core.exceptions import NotFound

        for key in _object_keys(row.path, row.name):
            try:
                raw = self._gcs_bucket().blob(key).download_as_bytes()
            except NotFound:
                continue
            except Exception as e:  # noqa: BLE001 — try the next candidate key
                log.warning("[gcs-fail] %s: %s: %s", key, type(e).__name__, e)
                continue
            return _decode_wav(raw)
        return None, None

    def _fetch_window(self, station: str, start: datetime, end: datetime) -> np.ndarray:
        """One window: stitch the overlapping clips into a gap-filled int16 array.
        Empty array if the window has no clip rows (matches QST 404)."""
        rows = self._query_rows(station, start, end)
        if not rows:
            return np.zeros(0, dtype=np.int16)
        clips = []
        sr = None
        for r in rows:
            pcm, csr = self._download_decode(r)
            if pcm is None or len(pcm) == 0:
                continue
            if sr is None:
                sr = csr or int(r.sample_rate or TARGET_FS)
            if (csr or sr) != sr:
                log.warning("[sr-skip] %s clip sr=%s != locked %s", station, csr, sr)
                continue
            clips.append((r.start_ts, pcm))
        if not clips:
            # Rows existed but nothing decoded from GCS. Fail-closed: never return
            # silence the caller would OVERWRITE a real blob with.
            raise RuntimeError(
                f"{station}: {len(rows)} clip rows but no GCS object decoded "
                f"for [{start:%Y-%m-%dT%H:%M}..{end:%H:%M}]"
            )
        total = round((end - start).total_seconds() * sr)
        return _stitch(clips, start, sr, total)

    def fetch_hour(self, station: str, hour_start: datetime, window_s: int) -> np.ndarray:
        """Pull a full clock hour as continuous int16 PCM. Same contract as
        ``Qst.fetch_hour``: concatenate the non-empty sub-windows."""
        segs, t, end = [], hour_start, hour_start + timedelta(hours=1)
        while t < end:
            w_end = min(t + timedelta(seconds=window_s), end)
            pcm = self._fetch_window(station, t, w_end)
            if len(pcm):
                segs.append(pcm)
            t = w_end
        return np.concatenate(segs) if segs else np.zeros(0, dtype=np.int16)
