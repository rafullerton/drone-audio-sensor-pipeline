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

import asyncio
import io
import json
import logging
import math

log = logging.getLogger("admin.mag")

MAG_PREFIX = "mag"
_EXT = {"mag-i16-flac": "flac", "mag-i16-gz": "gz"}


# A dead magnetometer is indistinguishable from a calm one to every check that
# looks at the FIELD: constant input means the baseline equals the signal, the
# residual is exactly zero, nothing crosses the threshold, and the page reports
# "the field is quiet" — the reassuring answer. Worse, zero variance scores as
# the calmest window obtainable, so a dead sensor earned a MORE confident
# heading than a working one. Nothing upstream catches it: the device reports
# dropped_samples 0 at 50 Hz, the signature verifies, the FLAC decodes, and the
# frame count is right. The samples are the only evidence.
RAIL_COUNTS = 32767              # int16 full scale; ±327.67 µT at the usual 0.01
RAIL_CLIP_FRACTION = 0.02        # a real ferrous mass CAN clip briefly — that's data
_RAIL_LABEL_UT = 327.7


def field_health(X, Y, Z, *, scale: float = 0.01) -> dict:
    """Whether these samples are a reading at all.

    Two failures, checked in order of specificity:

    * **railed** — samples pinned at the int16 limit. EP0EA reads ±327.67 µT on
      every axis, |B| = 567.55 = sqrt(3)x327.67, which is the rail magnitude and
      not a field. Brief clipping is tolerated (`RAIL_CLIP_FRACTION`) because a
      genuine ferrous mass close to the sensor does clip a few samples.
    * **frozen** — an axis that never changes by even one count. Catches a driver
      stuck mid-scale, which a rail-only test would pass.

    A large offset is NOT a fault and must not be flagged: EP0E5 (69.9 µT) and
    GW0DD (87.2 µT) sit well off zero from hard-iron distortion while varying
    normally, and they are working sensors.
    """
    import numpy as np

    lsb = float(scale) if scale else 0.01
    rail = (RAIL_COUNTS - 0.5) * lsb
    axes, railed, frozen = {}, [], []
    for name, a in (("x", X), ("y", Y), ("z", Z)):
        v = np.asarray(a, dtype=float)
        if v.size == 0:
            continue
        frac = float(np.mean(np.abs(v) >= rail))
        ptp = float(v.max() - v.min())
        axes[name] = {"rail_fraction": round(frac, 4),
                      "ptp_ut": round(ptp, 3),
                      "distinct": int(np.unique(v).size)}
        if frac > RAIL_CLIP_FRACTION:
            railed.append(name)
        elif ptp < lsb:          # not one quantization step of movement
            frozen.append(name)

    if railed:
        state = "railed"
        detail = (f"{'/'.join(a.upper() for a in railed)} pinned at the "
                  f"±{_RAIL_LABEL_UT} µT limit — this is the int16 rail, not a field")
    elif frozen:
        state = "frozen"
        detail = (f"{'/'.join(a.upper() for a in frozen)} never changed by a single "
                  f"count — the reading is stuck")
    else:
        state = "ok"
        detail = ""
    return {"ok": state == "ok", "state": state, "detail": detail,
            "railed_axes": railed, "frozen_axes": frozen, "axes": axes}


def _frame_ms(manifest: dict) -> int:
    """How long a frame covers, in ms — `duration_ms` if the device stated it,
    else derived from samples/rate. Used to test window OVERLAP; a frame that
    started before the window can still cover all of it."""
    d = int(manifest.get("duration_ms") or 0)
    if d > 0:
        return d
    rate = float(manifest.get("sample_rate") or 0)
    n = int(manifest.get("samples") or 0)
    return int(1000 * n / rate) if rate > 0 and n > 0 else 0


# A frame's samples are uniformly spaced only if the count matches the span it
# claims. Measured on the live fleet: healthy frames sit at 50.00 Hz implied
# against 50 declared, so anything past a few percent is real interior loss.
GAP_TOLERANCE = 0.05


def implied_rate(manifest: dict) -> float:
    """Samples per second the frame ACTUALLY carries, from count over span."""
    d = _frame_ms(manifest)
    n = int(manifest.get("samples") or 0)
    return (1000.0 * n / d) if d > 0 and n > 0 else 0.0


def frame_is_gapped(manifest: dict) -> bool:
    """True when a frame lost samples in its MIDDLE, so per-sample times cannot
    be reconstructed from the manifest.

    A late drain is not itself a fault: EP0F9 has a 481.5 s frame carrying 24077
    samples, which is exactly 50 Hz — long, but uniform and safe to plot. The
    tell is the count disagreeing with the span (that same device's 1123.9 s
    frame holds 30000 samples = 26.7 Hz implied, with 26195 dropped). Placing
    those at the declared 50 Hz would draw 600 s of trace for a 1124 s frame and
    misplace everything after the gap by minutes.
    """
    declared = float(manifest.get("sample_rate") or 0)
    got = implied_rate(manifest)
    if declared <= 0 or got <= 0:
        return False
    return abs(got - declared) / declared > GAP_TOLERANCE


def frame_segments(mans: list[dict], counts: list[int]) -> list[dict]:
    """Index->time base, one entry per DECODED frame.

    The route concatenates frames into one series, so without this the only way
    back to wall-clock is a single linear ramp from the first frame — which
    assumes every frame is uniform and abutting. Frames do abut (median gap
    21 ms), but one gapped frame shifts every timestamp after it.
    """
    segs, i0 = [], 0
    for m, n in zip(mans, counts):
        if n <= 0:
            continue
        segs.append({
            "i0": i0, "n": int(n),
            "ms": int(m.get("captured_ms") or 0),
            "hz": float(m.get("sample_rate") or 50.0) or 50.0,
            "gap": frame_is_gapped(m),
        })
        i0 += int(n)
    return segs


def sample_time_ms(segs: list[dict], i: int) -> int | None:
    """Wall-clock of concatenated sample `i`, timed from ITS OWN frame.

    Confines a gapped frame's error to that frame instead of letting it displace
    everything downstream. Inside a gapped frame the result is still only an
    estimate — the manifest does not say where the missing samples were — which
    is why those frames are flagged rather than silently trusted.
    """
    if not segs:
        return None
    lo, hi = 0, len(segs) - 1
    while lo < hi:                      # last segment starting at or before i
        mid = (lo + hi + 1) // 2
        if segs[mid]["i0"] <= i:
            lo = mid
        else:
            hi = mid - 1
    s = segs[lo]
    if not s["ms"]:
        return None
    return int(s["ms"] + (i - s["i0"]) / s["hz"] * 1000)


def sample_is_approx(segs: list[dict], i: int) -> bool:
    """Whether sample `i` sits inside a frame with interior gaps."""
    if not segs:
        return False
    lo, hi = 0, len(segs) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if segs[mid]["i0"] <= i:
            lo = mid
        else:
            hi = mid - 1
    return bool(segs[lo]["gap"])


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


def field_residual(X, Y, Z, *, baseline_s: float = 10.0, rate_hz: float = 50.0):
    """``(rx, ry, rz, strength)`` — the field with its slow baseline removed.

    THE REASON THIS EXISTS AS A VIEW. The three axes sit at very different DC
    levels (roughly +20 / -40 / +30 µT here), so plotting them raw autoscales to a
    37-105 µT span, measured across nine live sensors. A real 1-2 µT anomaly is
    then 3-11 pixels of a 230 px canvas — drawn, but invisible. Subtracting the
    baseline drops the offsets and lets the anomaly fill the scale.

    Same rolling median the bearing uses, so the view and the detection cannot
    disagree about what the baseline was.
    """
    import numpy as np

    X, Y, Z = np.asarray(X, float), np.asarray(Y, float), np.asarray(Z, float)
    n = min(len(X), len(Y), len(Z))
    if n == 0:
        z = np.zeros(0)
        return z, z, z, z
    X, Y, Z = X[:n], Y[:n], Z[:n]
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

    rx, ry, rz = X - _med(X), Y - _med(Y), Z - _med(Z)
    return rx, ry, rz, np.hypot(rx, ry)


def anomaly_bearing(X, Y, Z, *, baseline_s: float = 10.0, rate_hz: float = 50.0,
                    threshold_ut: float = NOISE_FLOOR_UT) -> list[dict]:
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
    """
    import numpy as np

    X, Y, Z = np.asarray(X, float), np.asarray(Y, float), np.asarray(Z, float)
    n = min(len(X), len(Y), len(Z))
    if n == 0:
        return []
    X, Y, Z = X[:n], Y[:n], Z[:n]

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


HEADING_WINDOW_S = 60.0      # "60 seconds of stable data", per the spec
HEADING_MAX_RESID_UT = NOISE_FLOOR_UT   # a window with an anomaly in it is not stable
HEADING_MAX_DIR_STD_DEG = 3.0           # nor is one where the sensor was being moved


def sensor_heading(X, Y, Z, *, rate_hz: float = 50.0,
                   window_s: float = HEADING_WINDOW_S,
                   scale: float = 0.01) -> dict | None:
    """Which way the sensor faces, relative to MAGNETIC north, from a quiet window.

    Uses the calmest `window_s` of data: with no anomaly and no movement, the
    field the device reads IS Earth's, so its direction in the body frame states
    the device's own rotation. Heading is the compass direction of body **+Y**
    (an Android handset's "top"), clockwise from magnetic north — level and
    face-up, +Y at north gives 0°, +Y at east gives 90°.

    ⚠ This does NOT rotate the anomaly bearing. `anomaly_bearing` already measures
    from the baseline field direction, i.e. it is ALREADY north-referenced;
    turning it by the heading as well would double-count the rotation and put
    every ray in the wrong place. The heading is for drawing which way the sensor
    points, and for the attitude fix below.

    WHAT IT DOES FIX. The signed angle in `anomaly_bearing` is computed in the
    body XY plane, so whether "positive" means clockwise as seen from above
    depends on which way body +Z points — a face-down sensor mirrors east and
    west. Earth's field dips downward in the northern hemisphere (~45-50° at
    these sites), so the sign of the vertical component resolves the flip from
    the data itself. Returned as `flip`, for the caller to apply.

    Returns None when no window is quiet enough — an unstable sensor has no
    meaningful fixed heading, and inventing one would point the map wrongly with
    no warning.

    ⚠ Also returns None for a DEAD sensor, and that check has to come first. The
    stability score rewards a field that does not move, so railed or frozen
    samples score PERFECTLY: EP0EA solved to heading 135.0 with dir_std -0.0 and
    resid_p95 0.0, beating every working sensor in the fleet. Silence and death
    look identical here, so the samples are tested before they are scored.
    """
    import numpy as np

    X, Y, Z = np.asarray(X, float), np.asarray(Y, float), np.asarray(Z, float)
    n = min(len(X), len(Y), len(Z))
    win = int(window_s * rate_hz)
    if n < win or win < 2:
        return None
    if not field_health(X, Y, Z, scale=scale)["ok"]:
        return None
    X, Y, Z = X[:n], Y[:n], Z[:n]

    # Score non-overlapping candidate windows by how little the field moves;
    # the calmest one is the best estimate of a fixed orientation.
    best = None
    for s in range(0, n - win + 1, max(1, win // 2)):
        bx, by, bz = X[s:s + win], Y[s:s + win], Z[s:s + win]
        ang = np.degrees(np.arctan2(-bx, by))
        # circular std, so a heading near 0/360 does not look wildly unstable
        c, sn = np.cos(np.radians(ang)).mean(), np.sin(np.radians(ang)).mean()
        R = min(1.0, float(np.hypot(c, sn)))
        dir_std = float(np.degrees(np.sqrt(-2.0 * np.log(R)))) if R > 0 else 999.0
        resid = float(np.percentile(np.hypot(bx - np.median(bx), by - np.median(by)), 95))
        score = dir_std + resid
        if best is None or score < best["score"]:
            best = {"score": score, "s": s, "dir_std": dir_std, "resid": resid,
                    "heading": float(np.degrees(np.arctan2(-np.median(bx), np.median(by))) % 360.0),
                    "bz": float(np.median(bz)),
                    "mag": float(np.median(np.sqrt(bx ** 2 + by ** 2 + bz ** 2)))}
    if best is None:
        return None
    stable = (best["resid"] <= HEADING_MAX_RESID_UT
              and best["dir_std"] <= HEADING_MAX_DIR_STD_DEG)
    if not stable:
        return None
    horiz = float(np.hypot(np.median(X[best["s"]:best["s"] + win]),
                           np.median(Y[best["s"]:best["s"] + win])))
    incl = math.degrees(math.atan2(-best["bz"], horiz)) if horiz > 0 else 0.0
    return {
        "heading": round(best["heading"], 1),
        "north": "magnetic",
        "window_s": window_s,
        "at_s": round(best["s"] / rate_hz, 1),
        "dir_std_deg": round(best["dir_std"], 2),
        "resid_p95_ut": round(best["resid"], 3),
        "field_ut": round(best["mag"], 2),
        "inclination_deg": round(incl, 1),
        # Attitude, and whether it can be trusted to flip the bearing sense.
        #
        # sign(bz) only says face-up/face-down for a device lying roughly LEVEL.
        # Measured on the live fleet, it is not: inclination came back +52° for one
        # sensor but -8°, -9°, -12° and -23° for others, and a negative inclination
        # is impossible at 30°N (Earth's field dips DOWN by ~45-50° here). Those
        # units are mounted on edge, so body Z is near-horizontal and carries no
        # attitude information at all.
        #
        # So the flip is applied ONLY when the geometry actually supports it. An
        # unresolved attitude leaves the sense untouched and says so — silently
        # mirroring east for west on a tilted mount is far worse than declining to
        # correct one that may not need it.
        **_attitude(incl),
    }


# Earth's inclination at these sites (Jordan/Kuwait, ~30°N) is about +45-50°.
# A level face-up device therefore reads a strongly POSITIVE computed inclination
# and a level face-down one a strongly negative one; anything in between means the
# device is not level and the vertical axis proves nothing.
_INCL_TRUSTED_DEG = 30.0


def _attitude(incl: float) -> dict:
    if incl >= _INCL_TRUSTED_DEG:
        return {"attitude": "face-up", "face_down": False, "flip": 1,
                "sense_trusted": True}
    if incl <= -_INCL_TRUSTED_DEG:
        return {"attitude": "face-down", "face_down": True, "flip": -1,
                "sense_trusted": True}
    return {"attitude": "tilted", "face_down": False, "flip": 1,
            "sense_trusted": False}


def events(rows: list, *, rate_hz: float = 50.0, t0_ms: int = 0,
           segs: list[dict] | None = None) -> list[dict]:
    """Group contiguous above-threshold samples into discrete EVENTS.

    This is what makes a real detection findable. Measured against live data, a
    pass peaks at ~2.5-2.7 µT and lasts 0.16-0.36 s — 8 to 18 samples at 50 Hz.
    In an hour-long window decimated to ~4000 points each bucket is ~44 samples,
    so the entire event occupies ONE PIXEL horizontally. The envelope keeps its
    amplitude, but no amount of vertical rescaling makes a 1 px feature findable
    by eye; it has to be listed and jumped to.

    Each event reports the peak, when it happened, how long it ran, and the
    bearing AT THE PEAK — the strongest sample is the best-conditioned estimate
    of direction, since the residual there is furthest above the noise.
    """
    out, i, n = [], 0, len(rows)
    while i < n:
        if rows[i]["bearing"] is None:
            i += 1
            continue
        j = i
        while j + 1 < n and rows[j + 1]["bearing"] is not None:
            j += 1
        span = rows[i:j + 1]
        pk = max(span, key=lambda r: r["strength"])
        # Timed from the peak's OWN frame. A single ramp off the first frame's
        # start assumes every frame is uniform, so one gapped frame anywhere in
        # the window moves every later event by minutes.
        if segs:
            t_ms = sample_time_ms(segs, pk["i"])
            approx = sample_is_approx(segs, pk["i"])
        else:
            t_ms = (t0_ms + int(pk["i"] / rate_hz * 1000)) if t0_ms else None
            approx = False
        out.append({
            "i": pk["i"],
            "t_ms": t_ms,
            "t_approx": approx,
            "peak_ut": round(float(pk["strength"]), 2),
            "dur_s": round((j - i + 1) / rate_hz, 2),
            "samples": j - i + 1,
            "bearing": pk["bearing"], "bearing_alt": pk["bearing_alt"],
        })
        i = j + 1
    out.sort(key=lambda e: -e["peak_ut"])
    return out


MAX_PLOT_POINTS = 4000


def decimate(series: list, keep: int = MAX_PLOT_POINTS) -> list:
    """Down-sample a trace for display, preserving the ENVELOPE.

    An hour at 50 Hz is ~180 000 samples per axis — several MB of JSON for a plot
    a few hundred pixels wide. Plain stride-sampling would drop the extremes
    between the samples it keeps, so a brief spike could vanish entirely: the one
    feature the page exists to show. Each bucket therefore contributes its MIN and
    its MAX, in time order, which keeps the visual envelope intact.
    """
    n = len(series)
    if n <= keep:
        return [round(float(v), 3) for v in series]
    step = n / (keep / 2)
    out = []
    i = 0.0
    while i < n:
        lo, hi = int(i), min(n, int(i + step))
        if hi <= lo:
            break
        chunk = series[lo:hi]
        a, b = min(chunk), max(chunk)
        # keep them in the order they occurred, so the line does not zig-zag
        first_is_min = chunk.index(a) <= chunk.index(b)
        out.append(round(float(a if first_is_min else b), 3))
        out.append(round(float(b if first_is_min else a), 3))
        i += step
    return out


def decimate_bearings(rows: list, keep: int = MAX_PLOT_POINTS) -> list:
    """Down-sample the bearing series WITHOUT losing a detection.

    Each bucket yields its STRONGEST firing sample if it has one, else its first
    quiet sample. Averaging or striding here would silently drop a short pass —
    the very event the operator is looking for.
    """
    n = len(rows)
    if n <= keep:
        return rows
    step = n / keep
    out, i = [], 0.0
    while i < n:
        lo, hi = int(i), min(n, int(i + step))
        if hi <= lo:
            break
        chunk = rows[lo:hi]
        fired = [r for r in chunk if r["bearing"] is not None]
        out.append(max(fired, key=lambda r: r["strength"]) if fired else chunk[0])
        i += step
    return out


class MagRepo:
    """Blob-side reader for magnetometer frames. Best-effort: an unreachable or
    unconfigured store degrades to 'no devices' rather than breaking the page."""

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._svc = None
        self._container = None
        # Heading is a property of how the sensor is MOUNTED, so it is solved once
        # on first load and reused — recomputing it every 5 s live poll would burn
        # the work for an answer that does not change, and would make the map ray
        # jitter as different windows won the stability score.
        self._heading: dict[str, dict] = {}

    def heading_for(self, device: str) -> dict | None:
        return self._heading.get(device)

    def learn_heading(self, device: str, X, Y, Z, rate_hz: float,
                      scale: float = 0.01) -> dict | None:
        """Solve and cache this sensor's heading, once. Returns the cached value
        untouched on later calls — including a cached failure, so a sensor that
        was never quiet is not re-scored on every poll."""
        if device in self._heading:
            return self._heading[device]
        h = sensor_heading(X, Y, Z, rate_hz=rate_hz, scale=scale)
        if h is not None:
            self._heading[device] = h
        return h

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
                     limit: int = 240, aliases: list[str] | None = None) -> list[dict]:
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
        # Start an hour EARLY: a frame that began at 09:59:40 covers 10:00 but is
        # filed under the 09 prefix, so listing only the window's own hours would
        # drop the frame that overlaps its opening seconds.
        hours = []
        cur = lo.replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=1)
        while cur <= hi and len(hours) < 27:
            hours.append(cur)
            cur += dt.timedelta(hours=1)

        # A sensor's frames can sit under MORE than one prefix. Mag was once filed
        # under the reporting Bench, so a window spanning the cutover would show
        # only its later half if we read the sensor's own prefix alone. The
        # caller passes the Bench ids that map to this sensor, and they are read
        # as the same sensor — the Bench is never an identity of its own.
        ids = [device] + [a for a in (aliases or []) if a and a != device]
        names: list[str] = []
        own: set[str] = set()
        for dev in ids:
            for h in hours:
                pfx = f"{MAG_PREFIX}/{dev}/{h:%Y/%m/%d/%H}-"
                try:
                    async for b in self._container.list_blobs(name_starts_with=pfx):
                        if b.name.endswith(".json"):
                            names.append(b.name)
                            if dev == device:
                                own.add(b.name)
                except Exception as e:  # noqa: BLE001
                    log.warning("mag list %s failed: %s", pfx, e)
        names.sort()

        # One blob GET per manifest, so an hour is ~58 round-trips. Serially that
        # is seconds of pure latency and the page looks hung; concurrently it is
        # one round-trip's worth. Bounded so a wide window cannot open hundreds
        # of sockets at once.
        out = []
        for m, nm in zip(await self._gather(self._read_json, names), names):
            if not m:
                continue
            t = int(m.get("captured_ms") or 0)
            # OVERLAP, not "starts inside". A frame is ~62 s long (duration_ms
            # ~61639 on live blobs), so a 1-minute window rarely contains a
            # frame's START even though a frame covers every second of it —
            # testing captured_ms alone returned nothing and the page looked
            # empty on its own default view.
            if t + _frame_ms(m) < start_ms or t > end_ms:
                continue
            m["_stem"] = nm[:-5]
            m["_own"] = nm in own
            out.append(m)
        # One instant, one frame. Reading two prefixes for the same sensor means a
        # re-filed frame could appear under both; concatenated, that would double
        # its samples and drag the time axis out. The sensor's OWN prefix wins.
        best: dict[int, dict] = {}
        for m in out:
            t = int(m.get("captured_ms") or 0)
            prev = best.get(t)
            if prev is None or (m.get("_own") and not prev.get("_own")):
                best[t] = m
        out = list(best.values())
        out.sort(key=lambda m: int(m.get("captured_ms") or 0))
        # Keep the NEWEST when truncating: a live view wants the latest frames,
        # and silently returning the oldest would look like the feed had stalled.
        return out[-limit:]

    async def _gather(self, fn, items: list, limit: int = 16) -> list:
        """Run `fn` over `items` concurrently, RESULTS IN INPUT ORDER.

        Order is the contract: the caller concatenates frames into one continuous
        series, so a shuffled result would splice the signal out of time order
        and invent discontinuities that read as anomalies.
        """
        if not items:
            return []
        sem = asyncio.Semaphore(limit)

        async def one(it):
            async with sem:
                return await fn(it)

        return list(await asyncio.gather(*(one(i) for i in items)))

    async def read_frames(self, mans: list[dict]) -> list:
        """`(X, Y, Z)` per manifest (None where unreadable), in manifest order."""
        return await self._gather(self.read_frame, list(mans))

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
