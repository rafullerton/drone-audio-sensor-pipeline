"""Magnetometer frames from the archive, decoded and reduced to a bearing.

Frames are written by ingest (`ingest/mag_store.py`) beside the audio archive,
under their own top-level prefix so audio scans never trip over them:

    mag/<DEVICE>/<YYYY>/<MM>/<DD>/<HH>-<MMSS>.flac|.gz   body, VERBATIM
    mag/<DEVICE>/<YYYY>/<MM>/<DD>/<HH>-<MMSS>.json       signed manifest

There is no catalog. The path is derived from device_id + captured_ms, so
discovery is a blob listing, not an index query.

THE BODY ALONE IS UNDECODABLE — every read needs its manifest:
  * `codec`       dispatch; never sniff content. `mag-i16-flac` AND `mag-i16-gz`
                  are both permanent (gz is the runtime fallback a handset emits
                  when its MediaCodec FLAC encoder faults, and a bad encoder
                  ships gz indefinitely).
  * `layout`      planar (X‖Y‖Z) vs interleaved.
  * `samples`     PER AXIS; total int16 = samples * 3.
  * `scale`       µT per LSB (0.01 today).
  * `sample_rate` the TRUE rate. Some encoders refuse 50 Hz, so a FLAC header may
                  declare 8000 while the samples are unchanged — trusting the
                  header is wrong by 160x.

⚠ The FLAC bodies declare an UNKNOWN total-sample count (STREAMINFO = 0, which
libsndfile reports as INT64_MAX). `sf.read` then tries to allocate that and dies
with "array is too big"; passing an explicit frame count fails too, because
soundfile seeks after every read and libsndfile cannot seek an unknown-length
stream. Verified against live blobs. So the count from the manifest is patched
into STREAMINFO before decoding — see `_flac_to_i16`.
"""

from __future__ import annotations

import io
import json
import logging
import math

log = logging.getLogger("admin.mag")

MAG_PREFIX = "mag"
_EXT = {"mag-i16-flac": "flac", "mag-i16-gz": "gz"}


def _flac_to_i16(body: bytes, total: int):
    """Decode a mag FLAC whose STREAMINFO declares an unknown length.

    Rewrites the 36-bit total-samples field with the count the manifest states,
    which is the only number that is actually trustworthy, then decodes normally.
    The audio itself is untouched — this edits a header field in a COPY, never
    the stored bytes, so the signed body on disk keeps its provenance.
    """
    import numpy as np
    import soundfile as sf

    b = bytearray(body)
    i = b.find(b"fLaC")
    if i < 0:
        raise ValueError("not a FLAC stream")
    si = i + 4 + 4                      # marker + first METADATA_BLOCK_HEADER
    if len(b) < si + 18:
        raise ValueError("truncated STREAMINFO")
    packed = int.from_bytes(b[si + 13:si + 18], "big")
    b[si + 13:si + 18] = ((packed & ~0xFFFFFFFFF) | (total & 0xFFFFFFFFF)).to_bytes(5, "big")
    pcm, _ = sf.read(io.BytesIO(bytes(b)), dtype="int16")
    return np.asarray(pcm).reshape(-1)


def decode_frame(body: bytes, manifest: dict):
    """One frame -> ``(X, Y, Z)`` in µT. Raises on an unknown codec/layout rather
    than guessing — a silently mis-sliced axis looks like real data."""
    import numpy as np

    codec = str(manifest.get("codec") or "")
    samples = int(manifest.get("samples") or 0)
    scale = float(manifest.get("scale") or 0.01)
    if samples <= 0:
        raise ValueError("manifest has no sample count")
    total = samples * 3

    if codec == "mag-i16-gz":
        import gzip
        pcm = np.frombuffer(gzip.decompress(body), dtype="<i2")
    elif codec == "mag-i16-flac":
        pcm = _flac_to_i16(body, total)
    else:
        raise ValueError(f"unknown mag codec {codec!r}")

    if len(pcm) < total:
        # Short read is real (the FLAC writer is being fixed) — use what decoded
        # rather than padding, and let the caller see the shortfall.
        samples = len(pcm) // 3
        if samples <= 0:
            raise ValueError("frame decoded to nothing")
        total = samples * 3
    pcm = pcm[:total]

    layout = str(manifest.get("layout") or "planar")
    if layout == "planar":
        X, Y, Z = pcm[0:samples], pcm[samples:2 * samples], pcm[2 * samples:3 * samples]
    elif layout == "interleaved":
        X, Y, Z = pcm[0::3], pcm[1::3], pcm[2::3]
    else:
        raise ValueError(f"unknown mag layout {layout!r}")
    return X * scale, Y * scale, Z * scale


# Quiescent residual measured on FOUR stationary bench units, ~12.5k samples each
# (2026-08-14): median 0.31-0.35 µT, p99 0.83-0.95, max 1.20-1.40. So anything under
# ~1.4 µT is the sensor's own noise. The default sits just above the observed max —
# at 0.3 µT every single sample "detects", which is worse than showing nothing.
NOISE_FLOOR_UT = 1.5

# A dead magnetometer is INVISIBLE to every other signal we have.
#
# EP0EA (monitor BENCH-045) emits frames whose every sample on all three axes sits
# pinned at the int16 rail — x -32768, y -32768, z +32767, zero variance. The
# device does not know: its SoH says `dropped_samples: 0, observed_hz: 50`, the
# manifest verifies, the FLAC decodes, the frame count is right. Nothing upstream
# is in a position to catch it.
#
# It is also the failure mode that reads WELL. Constant samples mean the rolling
# baseline equals the signal, so the residual is exactly zero, so every bearing
# falls under threshold and the page reports "nothing above threshold — the field
# is quiet". A dead sensor renders identically to a calm one, and the calm reading
# is the reassuring one. Hence detection here, at the only layer that sees the
# samples.
#
# Deliberately NOT a device allowlist. The next sensor to fail this way should be
# caught for free, and a hardcoded id would quietly stop being true the moment
# EP0EA is swapped out.
_I16_MAX, _I16_MIN = 32767, -32768

# Fraction of railed samples that means "broken" rather than "clipped a transient".
# A genuinely strong nearby mass CAN drive an axis into the rail for a few samples,
# and that is real data with a clipped peak. Sustained railing is not a field.
RAIL_FRACTION_BROKEN = 0.01

# Below this a window is too short to judge: a flat run of a few samples proves
# nothing, whereas at 0.01 µT/LSB (~30x finer than the 0.3 µT noise floor) a real
# sensor cannot hold a constant across a full second.
_MIN_SAMPLES_TO_JUDGE = 50


def frame_health(X, Y, Z, *, scale: float = 0.01) -> dict:
    """Is this window a real field measurement, or a broken sensor?

    Returns ``{ok, reason, detail, railed_fraction, flat_axes}``. `ok` False means
    the samples are not a field and MUST NOT be reduced to a bearing — see
    `anomaly_bearing`, which refuses them.

    Two checks, both on the decoded window:

    * **railed** — samples at the int16 extremes. Checked in µT against the rail
      implied by `scale` rather than on raw counts, because by here the counts are
      already scaled and re-deriving them would just reintroduce the scale bug this
      is meant to catch. EP0EA is 100% railed on all three axes, which decodes to
      |B| = sqrt(3) * 327.67 = 567.6 µT — a number that looks like a plausible-ish
      strong field until you notice it is exactly the rail magnitude.
    * **flatlined** — an axis with zero peak-to-peak. A stuck value that is NOT at
      the rail (a frozen driver, a held buffer) produces no variance either, and
      is just as dead, but would pass a rail-only test.

    Both are reported per axis so a single failed axis is distinguishable from a
    wholly dead part.
    """
    import numpy as np

    A = [np.asarray(v, float) for v in (X, Y, Z)]
    n = min((len(a) for a in A), default=0)
    if n == 0:
        return {"ok": True, "reason": None, "detail": "", "railed_fraction": 0.0,
                "flat_axes": []}
    A = [a[:n] for a in A]
    sc = abs(float(scale)) or 0.01
    rail_hi, rail_lo = _I16_MAX * sc, _I16_MIN * sc
    tol = sc / 2.0                      # within half an LSB of the rail

    names = ("x", "y", "z")
    railed = {k: float(np.mean((a >= rail_hi - tol) | (a <= rail_lo + tol)))
              for k, a in zip(names, A)}
    worst = max(railed.values())
    bad_rail = [k for k, f in railed.items() if f >= RAIL_FRACTION_BROKEN]
    if bad_rail:
        return {
            "ok": False, "reason": "railed",
            "detail": (f"{'/'.join(bad_rail)} pinned at the int16 rail "
                       f"({worst * 100:.0f}% of samples) — the sensor is not "
                       f"reporting a field"),
            "railed_fraction": round(worst, 4), "flat_axes": bad_rail}

    if n >= _MIN_SAMPLES_TO_JUDGE:
        flat = [k for k, a in zip(names, A) if float(np.ptp(a)) == 0.0]
        if flat:
            return {
                "ok": False, "reason": "flatlined",
                "detail": (f"{'/'.join(flat)} held a constant across {n} samples — "
                           f"a live sensor cannot, its own noise is ~30x the LSB"),
                "railed_fraction": round(worst, 4), "flat_axes": flat}

    return {"ok": True, "reason": None, "detail": "",
            "railed_fraction": round(worst, 4), "flat_axes": []}


def anomaly_bearing(X, Y, Z, *, baseline_s: float = 10.0, rate_hz: float = 50.0,
                    threshold_ut: float = NOISE_FLOOR_UT, health: dict | None = None,
                    scale: float = 0.01) -> list[dict]:
    """Per-sample bearing to a magnetic anomaly, in degrees from magnetic north.

    A passing ferrous mass perturbs the field. Subtracting a slow baseline leaves
    the perturbation; its direction in the horizontal plane is the line of
    bearing.

    NORTH COMES FROM THE FIELD ITSELF. The baseline's own horizontal direction IS
    magnetic north as the device sees it, so the bearing is measured as the angle
    from baseline-horizontal to residual-horizontal. That avoids needing a device
    heading, which nothing reports — the SoH IMU block has tilt and orientation
    but no heading at all.

    ⚠ TWO HONEST LIMITS, both surfaced rather than hidden:

    * A dipole perturbation gives an AXIS, not a direction: an object passing
      north and one passing south produce the same residual line. `ambiguous` is
      always True here, and `bearing_alt` carries the opposite end. Resolving it
      needs motion across the pass, which is a judgement for the operator (or a
      later tracker), not something to silently pick.
    * The result is MAGNETIC, not true. No declination is applied because there
      is no declination model here, and a wrong correction is worse than a
      labelled raw one (~+4-5° E at the Jordan sites).

    Returns one row per sample: ``{i, t_s, bearing, bearing_alt, strength,
    ambiguous}``, with `bearing` None while the residual is under `threshold_ut`
    — below that the direction is noise, and drawing it would be inventing a
    detection.

    A BROKEN SENSOR GETS NO BEARINGS AT ALL — the empty list, not a list of None.
    Pass `health` to reuse an already-computed verdict; otherwise it is computed
    here, so no caller can skip the check by forgetting it. This matters because
    broken data does not fail loudly: railed samples are CONSTANT, so the residual
    is exactly zero and the maths below runs happily to "quiet field". Refusing is
    the honest answer, and it means the expensive rolling median is skipped for
    data that could never produce a bearing anyway.
    """
    import numpy as np

    X, Y, Z = np.asarray(X, float), np.asarray(Y, float), np.asarray(Z, float)
    n = min(len(X), len(Y), len(Z))
    if n == 0:
        return []
    X, Y, Z = X[:n], Y[:n], Z[:n]

    if health is None:
        health = frame_health(X, Y, Z, scale=scale)
    if not health.get("ok", True):
        return []

    # Baseline = rolling median. Median, not mean, so a strong transient does not
    # drag the very reference it is being measured against.
    win = max(3, int(baseline_s * rate_hz))
    win = min(win, n if n % 2 else n - 1) or 1
    if win % 2 == 0:
        win += 1

    def _med(a):
        if win >= n:
            return np.full(n, float(np.median(a)))
        pad = win // 2
        padded = np.pad(a, pad, mode="edge")
        idx = np.arange(n)[:, None] + np.arange(win)[None, :]
        return np.median(padded[idx], axis=1)

    bx, by, bz = _med(X), _med(Y), _med(Z)
    rx, ry = X - bx, Y - by                      # horizontal residual (body frame)
    strength = np.hypot(rx, ry)

    # Baseline horizontal direction = magnetic north as this device sees it.
    nx, ny = bx, by
    nnorm = np.hypot(nx, ny)
    out = []
    for i in range(n):
        s = float(strength[i])
        if s < threshold_ut or nnorm[i] <= 0:
            out.append({"i": i, "t_s": i / rate_hz, "bearing": None,
                        "bearing_alt": None, "strength": round(s, 4),
                        "ambiguous": True})
            continue
        # angle of the residual measured FROM north, clockwise
        ang = math.degrees(math.atan2(
            rx[i] * ny[i] - ry[i] * nx[i],        # cross  (east component)
            rx[i] * nx[i] + ry[i] * ny[i],        # dot    (north component)
        ))
        b = ang % 360.0
        out.append({"i": i, "t_s": i / rate_hz, "bearing": round(b, 1),
                    "bearing_alt": round((b + 180.0) % 360.0, 1),
                    "strength": round(s, 4), "ambiguous": True})
    return out


class MagRepo:
    """Blob-side reader for magnetometer frames. Best-effort: an unreachable or
    unconfigured store degrades to 'no devices' rather than breaking the page."""

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._svc = None
        self._container = None

    @property
    def configured(self) -> bool:
        return self._container is not None

    async def connect(self) -> None:
        conn = getattr(self._cfg, "replay_blob_connection_string", "") or ""
        acct = getattr(self._cfg, "replay_blob_account_url", "") or ""
        name = getattr(self._cfg, "replay_blob_container", "audio")
        try:
            from azure.storage.blob.aio import BlobServiceClient
            if conn:
                self._svc = BlobServiceClient.from_connection_string(conn)
            elif acct:
                from azure.identity.aio import DefaultAzureCredential
                self._cred = DefaultAzureCredential()
                self._svc = BlobServiceClient(acct, credential=self._cred)
            else:
                log.info("mag: no blob config; page disabled")
                return
            self._container = self._svc.get_container_client(name)
            log.info("mag: reading %s/%s/", name, MAG_PREFIX)
        except Exception as e:  # noqa: BLE001
            log.warning("mag connect failed: %s", e)

    async def devices(self) -> list[str]:
        """Devices that actually have mag data — the picker must not offer the
        other 150 sensors, none of which will ever have a frame."""
        if self._container is None:
            return []
        out = set()
        try:
            async for p in self._container.walk_blobs(
                    name_starts_with=f"{MAG_PREFIX}/", delimiter="/"):
                nm = getattr(p, "name", "")
                if nm.endswith("/"):
                    out.add(nm.split("/")[1])
        except Exception as e:  # noqa: BLE001
            log.warning("mag device list failed: %s", e)
        return sorted(out)

    async def frames(self, device: str, start_ms: int, end_ms: int,
                     limit: int = 240) -> list[dict]:
        """Manifests for one device's frames overlapping a window, newest last.

        Lists per UTC hour because the path is hour-partitioned, so a window only
        touches the hours it spans. `limit` bounds the fetch: frames are ~500 ms
        each, so an hour is thousands of blobs and asking for a day would be a
        request that cannot finish.
        """
        import datetime as dt

        if self._container is None or not device:
            return []
        lo = dt.datetime.fromtimestamp(start_ms / 1000, dt.timezone.utc)
        hi = dt.datetime.fromtimestamp(end_ms / 1000, dt.timezone.utc)
        hours, cur = [], lo.replace(minute=0, second=0, microsecond=0)
        while cur <= hi and len(hours) < 26:
            hours.append(cur)
            cur += dt.timedelta(hours=1)

        names: list[str] = []
        for h in hours:
            pfx = f"{MAG_PREFIX}/{device}/{h:%Y/%m/%d/%H}-"
            try:
                async for b in self._container.list_blobs(name_starts_with=pfx):
                    if b.name.endswith(".json"):
                        names.append(b.name)
            except Exception as e:  # noqa: BLE001
                log.warning("mag list %s failed: %s", pfx, e)
        names.sort()

        out = []
        for nm in names:
            m = await self._read_json(nm)
            if not m:
                continue
            t = int(m.get("captured_ms") or 0)
            if not (start_ms <= t <= end_ms):
                continue
            m["_stem"] = nm[:-5]
            out.append(m)
        out.sort(key=lambda m: int(m.get("captured_ms") or 0))
        # Keep the NEWEST when truncating: a live view wants the latest frames,
        # and silently returning the oldest would look like the feed had stalled.
        return out[-limit:]

    async def _read_json(self, name: str) -> dict | None:
        try:
            s = await self._container.get_blob_client(name).download_blob()
            return json.loads(await s.readall())
        except Exception as e:  # noqa: BLE001
            log.warning("mag manifest %s failed: %s", name, e)
            return None

    async def read_frame(self, manifest: dict):
        """``(X, Y, Z)`` µT for one manifest, or None if the body is unreadable."""
        stem = manifest.get("_stem")
        ext = _EXT.get(str(manifest.get("codec") or ""))
        if self._container is None or not stem or not ext:
            return None
        try:
            s = await self._container.get_blob_client(f"{stem}.{ext}").download_blob()
            return decode_frame(await s.readall(), manifest)
        except Exception as e:  # noqa: BLE001
            log.warning("mag body %s.%s failed: %s", stem, ext, e)
            return None

    async def close(self) -> None:
        for c in (self._svc, getattr(self, "_cred", None)):
            try:
                if c is not None:
                    await c.close()
            except Exception:  # noqa: BLE001
                pass
