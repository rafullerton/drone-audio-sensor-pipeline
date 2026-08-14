"""Magnetometer frames -> Blob, stored VERBATIM beside the audio archive.

Layout mirrors the audio filename convention so the same tooling can find a
device-hour, under its own top-level prefix so audio scans never trip over it:

    mag/<DEVICE>/<YYYY>/<MM>/<DD>/<HH>-<MMSS>.flac   body, exactly as received
    mag/<DEVICE>/<YYYY>/<MM>/<DD>/<HH>-<MMSS>.gz     (extension follows `codec`)
    mag/<DEVICE>/<YYYY>/<MM>/<DD>/<HH>-<MMSS>.json   the signed manifest

WHY THE BODY IS NEVER TRANSCODED
The device's JWS manifest is bound to the body by hash. Re-encoding to WAV or
Parquet would produce an artifact that can no longer be verified against the
signature the device produced, ending its provenance at the ingest boundary.
The stored bytes are the signed bytes.

It also keeps the two live codecs honest. `mag-i16-flac` and `mag-i16-gz` are
BOTH permanent: gzip is the runtime fallback the phone emits when its MediaCodec
FLAC encoder faults, so a handset with a bad encoder ships gzip indefinitely.
Normalising would mean transcoding every frame forever to erase a distinction the
manifest already records.

WHY THE MANIFEST IS WRITTEN BESIDE IT
The body ALONE IS UNDECODABLE. A reader needs `codec` (dispatch — never sniff
content), `layout` (planar vs interleaved), `samples` (PER AXIS; total int16 =
samples*3) and `scale`. Most importantly it needs `sample_rate`: some encoders
refuse 50 Hz, so a mag-i16-flac header may DECLARE 8000 while the samples are
unchanged. A consumer that trusts the FLAC header is wrong by 160x. `scale` is
0.01 uT/LSB, ~30x finer than the sensor's noise floor, so int16 is lossless in
practice and float storage would cost ~4x for no recoverable information.

The path is DERIVED from device_id + captured_ms, so a frame is addressable by
computation — no index doc, no lookup. Cosmos keeps the SoH telemetry (including
the mag* health fields); the waveform bulk stays here.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging

log = logging.getLogger("ingest.mag")

# codec -> body file extension. Dispatch on the manifest's codec, never on
# content sniffing, and expect both permanently.
_EXT = {"mag-i16-flac": "flac", "mag-i16-gz": "gz"}


def resolve_sensor(monitor_id: str, pairs: dict, known_kit: dict | None = None) -> str:
    """Monitor (Gauger/BENCH) id -> the SENSOR it watches, else the monitor id.

    A Gauger is a health monitor bolted to a gov station; the magnetometer is
    measuring the STATION's environment, so the frame belongs to the station.
    Storing it under the monitor's own name buries it under a device nobody
    correlates against detections.

    Same precedence as `soh_history.monitor_soh_docs`, which already attributes a
    monitor's SoH to its sensor: `sensors:pairing` (auto co-location) WINS, then
    KNOWN_KIT (static fallback for OCONUS kit at 0/0 GPS that cannot auto-pair).

    Falls back to the monitor id when unpaired — never drop a frame over a missing
    mapping. Frames are memory-only on the device with no retry, so a dropped one
    is gone; a frame under the wrong name is at least recoverable by rename.
    """
    for prec in (pairs or {}).values():
        rec = prec
        if not isinstance(rec, dict):
            try:
                rec = json.loads(rec)
            except (TypeError, ValueError):
                continue
        if rec.get("gauger_id") == monitor_id and rec.get("gov_id"):
            return str(rec["gov_id"])
    return str((known_kit or {}).get(monitor_id) or monitor_id)


def frame_stem(device_id: str, captured_ms: int, *, prefix: str = "mag") -> str:
    """`mag/<DEV>/<YYYY>/<MM>/<DD>/<HH>-<MMSS>` — everything but the extension.

    Deterministic, so a consumer can compute a frame's location from a device and
    a timestamp instead of consulting an index.
    """
    t = dt.datetime.fromtimestamp((captured_ms or 0) / 1000.0, dt.timezone.utc)
    return (f"{prefix}/{device_id}/{t:%Y}/{t:%m}/{t:%d}/"
            f"{t:%H}-{t:%M}{t:%S}")


def body_extension(codec: str) -> str:
    return _EXT.get(codec, "bin")


class MagBlobStore:
    """Writes one frame (body + manifest sidecar) per call. Best-effort by
    design: the device holds frames in memory with no spool and no retry, so a
    failed write is a lost frame either way — the spec treats gaps as normal and
    unrecoverable. We therefore never fail the request on a storage error, we
    log it, so a blob hiccup cannot also break the SoH heartbeat riding alongside.
    """

    def __init__(self, *, account: str, key: str, container: str,
                 prefix: str = "mag", suffix: str = "core.usgovcloudapi.net") -> None:
        self._account = account
        self._key = key
        self._container = container
        self._prefix = prefix
        self._suffix = suffix

    @property
    def enabled(self) -> bool:
        return bool(self._account and self._key and self._container)

    def _client(self, blob_name: str):
        from azure.storage.blob import BlobClient  # lazy: only when mag is configured
        return BlobClient(
            account_url=f"https://{self._account}.blob.{self._suffix}",
            container_name=self._container, blob_name=blob_name,
            credential=self._key,
        )

    def _put(self, blob_name: str, data: bytes, content_type: str) -> None:
        from azure.storage.blob import ContentSettings
        self._client(blob_name).upload_blob(
            data, overwrite=True,
            content_settings=ContentSettings(content_type=content_type),
        )

    def write_sync(self, *, device_id: str, captured_ms: int, codec: str,
                   body: bytes, manifest: dict) -> str:
        """`device_id` is the SENSOR the frame is filed under (already resolved
        from the reporting monitor by `resolve_sensor`); the monitor's own id
        travels in the manifest as `monitor_id`."""
        stem = frame_stem(device_id, captured_ms, prefix=self._prefix)
        body_name = f"{stem}.{body_extension(codec)}"
        self._put(body_name, body, "application/octet-stream")
        # Sidecar last: if the body write fails there is no manifest pointing at a
        # frame that isn't there. A manifest without a body is the recoverable
        # direction (you can see a frame was expected); the reverse is not.
        self._put(f"{stem}.json",
                  json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode(),
                  "application/json")
        return body_name

    async def write(self, *, device_id: str, captured_ms: int, codec: str,
                    body: bytes, manifest: dict) -> str:
        """Off the event loop — the Blob SDK here is synchronous."""
        return await asyncio.to_thread(
            self.write_sync, device_id=device_id, captured_ms=captured_ms,
            codec=codec, body=body, manifest=manifest,
        )
