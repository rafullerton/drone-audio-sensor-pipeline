"""Magnetometer anomaly events -> Cosmos (`mag_anomalies`).

A ferrous mass moving past a station perturbs the local field. Subtracting a slow
baseline leaves the perturbation; a contiguous run of samples above the noise
floor is ONE event, summarised to the five fields an operator actually wants:

    sensor · time · duration · peak · azimuth

WHY IT RUNS HERE, IN INGEST
The mag path has no queue. Frames go device -> `/v1/mag` -> blob, deliberately
with no Redis ring (~7.6 KB x 25 frames/min is not worth buffering, and the
archiver could not drain it anyway — its decoder is int16 MONO, which would
collapse x/y/z). So the only place a frame exists in memory, already
authenticated and already attributed to a sensor, is this request. Anywhere else
means re-reading it back out of blob storage on a poll.

At ~23 frames/min fleet-wide the work is negligible, but it is still strictly
best-effort and OFF the event loop: a detector fault must never cost the frame.
The device holds frames in memory with no spool and no retry, so a 5xx here is
permanent data loss — the same reason the blob write is best-effort.

Numpy and soundfile are imported LAZILY, inside the functions. Ingest is the
front door for the entire fleet; an import-time failure of an analysis dependency
must degrade to "no anomaly detection", never to "no ingest".

WHAT IS NOT MEASURED, AND WHY IT IS NOT GUESSED
* The azimuth is MAGNETIC, not true. No declination model exists here and a wrong
  correction is worse than a labelled raw one (~+4-5 deg E at the Jordan sites).
* A dipole perturbation gives an AXIS, not a direction — a mass passing north and
  one passing south leave the same residual line. `azimuth_alt` carries the
  opposite end and `ambiguous` is always true. Resolving it needs motion across
  the pass, which is the operator's call, not something to silently pick.
* North comes from the FIELD ITSELF: the baseline's horizontal direction is
  magnetic north as this device sees it. Nothing reports a device heading.
"""

from __future__ import annotations

import io
import logging
import math

log = logging.getLogger("ingest.mag_anomaly")

# Quiescent residual measured on four stationary bench units, ~12.5k samples each
# (2026-08-14): median 0.31-0.35 uT, p99 0.83-0.95, max 1.20-1.40. The floor sits
# just above the observed max — at 0.3 uT every sample "detects", which is worse
# than reporting nothing.
NOISE_FLOOR_UT = 1.5
# Publish gate, applied to an event's PEAK after detection. Deliberately separate
# from NOISE_FLOOR_UT, which defines an event's EXTENT: a run must start somewhere,
# and the low floor is what gives duration, azimuth and shape their true span.
#
# Raising NOISE_FLOOR_UT instead does NOT work, and the failure is not obvious.
# `duration_ms` is time spent ABOVE the floor, so lifting the floor toward an
# event's peak collapses its duration toward zero and MIN_EVENT_MS then rejects
# it. Re-running the real detector over the reference events at floor=2.4 lost 3
# of the 6 strongest events on record -- including the 4th-largest ever -- while
# the same 2.4 applied as a PEAK gate keeps all of them with correct durations.
#
# 2.4 sits just under the weakest operator-confirmed event (2.46 uT). Measured
# over 93.7 h / 1861 events: the whole population lies between 1.5 and 2.75 with
# nothing at all between 2.8 and 5.0, so a gate of 3.0 would discard every
# confirmed event and keep one outlier. 2.4 keeps ~41 events = 10.5/day fleet-wide
# (0.48 per sensor per day), a 45x cut.
#
# NOTE the population is dominated by the noisiest sensor (EJ0DE fires ~100x more
# than a quiet sensor at the SAME site), so one fleet-wide number lets the loudest
# unit set the bar for everyone. A per-sensor gate (k x that sensor's own residual
# sigma) is the better eventual design.
MIN_PEAK_UT = 2.4
BASELINE_S = 10.0
# A one-sample excursion is noise, not a passing mass. 100 ms = 5 samples at 50 Hz.
MIN_EVENT_MS = 100
# Runaway guard: a frame that somehow yields hundreds of events is a broken sensor
# describing itself, not traffic. Record the truncation rather than flooding.
MAX_EVENTS_PER_FRAME = 40

RAIL_COUNTS = 32767              # int16 full scale; ±327.67 uT at the usual 0.01
RAIL_CLIP_FRACTION = 0.02        # a genuine ferrous mass CAN clip briefly

# A frame whose samples are not evenly spaced across `duration_ms` cannot have its
# per-sample times reconstructed, and time/duration are two of the five fields we
# publish. EJ0E0 and EP0F9 miss drains and emit 17-29 minute frames capped at the
# ring size (samples=30000 exactly, dropped_samples in the thousands), so their
# `observed_hz` reads 17-30. That is NOT a slow sensor — it is a late drain with
# the middle missing. Placing sample i at t0 + i/rate would misplace points by up
# to ~18 minutes, so such frames are skipped outright.
RATE_TOLERANCE = 0.05            # 5% disagreement between stated and actual rate

# The aggregate rate check above is necessary but NOT sufficient: a frame with an
# INTERNAL splice can span exactly the right duration at exactly the right average
# rate and still be time-garbage. BENCH-018/2026/08/17/01-3004 is the worked case —
# 3395 samples / 67880 ms = 50.00 Hz exactly, dropped_samples=0, so the rate gate
# passes at 0.00% disagreement — while |B| jumps 29 uT on ONE axis in ONE 20 ms
# step and then HOLDS at the new level. The residual detector reads each splice as
# a huge multi-second event with an arbitrary azimuth: that single frame produced 5
# of the 7 largest events ever recorded.
#
# So gate on per-sample CONTINUITY instead. A real ferrous mass moving past at
# vehicle speed changes the field smoothly over seconds; it cannot move it several
# uT between two samples 20 ms apart. Measured |B| step, same device:
#     healthy frame          p50 0.093  p99 0.36   MAX 0.55 uT
#     verified REAL pass     p50 0.111  p99 0.40   MAX 0.55 uT   (EP0E5, 9.05 uT)
#     the spliced frame      p50 0.123  p99 2.21   MAX 20.22 uT
# 2.5 uT sits ~4x above the healthy maximum and ~8x below the artifact.
#
# WHY A STEP GATE AND NOT AN AMPLITUDE GATE: EP0E5 (69.9 uT) and GW0DD (87.2 uT)
# are working sensors with genuine hard-iron offsets, and EP0E5 produced the only
# confirmed real event in the dataset. They have large OFFSETS but ordinary
# per-sample deltas, so continuity leaves them alone where amplitude would kill
# them. Never cull magnetometer events by peak magnitude.
MAX_STEP_UT = 2.5

_EXPECTED_LSB = 0.01


def _flac_to_i16(body: bytes, total: int):
    """Decode a mag FLAC whose STREAMINFO declares an UNKNOWN length.

    The device's encoder writes total-samples = 0 for a stream it cannot seek back
    over. libsndfile reports that as INT64_MAX, so the obvious `sf.read` tries to
    allocate it and dies with "array is too big"; passing an explicit frame count
    fails too, because soundfile seeks after every read and an unknown-length
    stream is unseekable. So the count from the manifest — the only trustworthy
    number — is patched into STREAMINFO first.

    Edits a COPY. The stored body keeps its bytes, and therefore its signature.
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
    """One frame -> ``(X, Y, Z)`` in uT.

    Raises on an unknown codec or layout rather than guessing: a mis-sliced axis
    looks exactly like real data. Both codecs are permanent — `mag-i16-gz` is the
    runtime fallback a handset emits when its MediaCodec FLAC encoder faults, so a
    bad encoder ships gz indefinitely. Dispatch on `codec`, never sniff content.
    """
    import numpy as np

    codec = str(manifest.get("codec") or "")
    samples = int(manifest.get("samples") or 0)
    scale = float(manifest.get("scale") or _EXPECTED_LSB)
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
        # A short read is real. Use what decoded rather than padding — padding
        # would invent samples and shift every timestamp after the gap.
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


def frame_usable(X, Y, Z, manifest: dict) -> tuple[bool, str]:
    """Can these samples produce an honest event? ``(ok, reason)``.

    Four ways a frame is real-looking but unusable, all seen in live data:

    * **railed** — every sample pinned at the int16 limit. EP0EA (monitor
      BENCH-045) reads ±327.67 uT on all three axes; |B| = 567.55 = sqrt(3) x
      327.67, the rail magnitude, not a field. It is the failure that reads BEST:
      constant samples mean a zero residual, so a naive detector reports a
      beautifully quiet site forever. Brief clipping is tolerated because a real
      mass close to the sensor does clip a few samples.
    * **frozen** — an axis that never moves by one count. A stuck driver holding a
      plausible mid-scale value passes a rail-only test.
    * **gapped** — samples not evenly spaced across `duration_ms` (see
      RATE_TOLERANCE). Time and duration would be fiction.
    * **spliced** — an INTERNAL discontinuity with a perfect aggregate rate (see
      MAX_STEP_UT). `gapped` cannot see it: the frame spans the right duration at
      the right average rate, but the field teleports mid-frame.

    A LARGE OFFSET IS NOT A FAULT. EP0E5 (69.9 uT) and GW0DD (87.2 uT) sit well
    above Earth's 25-65 uT from hard-iron distortion near ferrous mounting, and
    vary normally. They are working sensors and must keep detecting.
    """
    import numpy as np

    scale = float(manifest.get("scale") or _EXPECTED_LSB) or _EXPECTED_LSB
    rail = (RAIL_COUNTS - 0.5) * scale
    for name, a in (("X", X), ("Y", Y), ("Z", Z)):
        v = np.asarray(a, dtype=float)
        if v.size == 0:
            return False, "empty"
        if float(np.mean(np.abs(v) >= rail)) > RAIL_CLIP_FRACTION:
            return False, f"railed:{name}"
        if float(v.max() - v.min()) < scale:
            return False, f"frozen:{name}"

    n = min(len(X), len(Y), len(Z))
    stated = float(manifest.get("sample_rate") or 0)
    dur_ms = int(manifest.get("duration_ms") or 0)
    if stated > 0 and dur_ms > 0 and n > 1:
        actual = (n - 1) * 1000.0 / dur_ms
        if abs(actual - stated) / stated > RATE_TOLERANCE:
            return False, f"gapped:{actual:.1f}Hz_vs_{stated:.0f}Hz"

    # spliced — a discontinuity the aggregate rate cannot see (see MAX_STEP_UT).
    if n > 1:
        B = np.sqrt(np.asarray(X[:n], dtype=float) ** 2
                    + np.asarray(Y[:n], dtype=float) ** 2
                    + np.asarray(Z[:n], dtype=float) ** 2)
        step = float(np.abs(np.diff(B)).max())
        if step > MAX_STEP_UT:
            return False, f"spliced:{step:.1f}uT"
    return True, ""


def find_events(X, Y, Z, *, captured_ms: int, rate_hz: float = 50.0,
                baseline_s: float = BASELINE_S,
                threshold_ut: float = NOISE_FLOOR_UT,
                min_event_ms: int = MIN_EVENT_MS,
                min_peak_ut: float = 0.0) -> list[dict]:
    """Contiguous excursions above the noise floor, one dict per event.

    ``{start_ms, duration_ms, peak_ut, azimuth_deg, azimuth_alt_deg, ambiguous,
    samples, truncated_start, truncated_end}``

    The baseline is a rolling MEDIAN, not a mean, so a strong transient cannot
    drag the very reference it is being measured against.

    INHERENT LIMIT, worth knowing before tuning `baseline_s`: an excursion lasting
    longer than HALF the baseline window becomes the majority of its own window,
    so the median follows it and the residual collapses. At the default 10 s that
    is ~5 s of continuous perturbation. This is a property of median baselining,
    not a bug, and it is arguably right — a mass that parks next to the sensor IS
    the new ambient field. But it does mean this detector finds things that PASS,
    not things that arrive and stay. Widen `baseline_s` to catch slower passes, at
    the cost of tracking real ambient drift more sluggishly.

    `min_peak_ut` is the PUBLISH gate (see MIN_PEAK_UT) and defaults to 0.0 = off,
    so the detector's own behaviour is unchanged unless a caller asks for it. It is
    applied to the finished event's peak, AFTER `threshold_ut` has established the
    event's extent -- never confuse the two, see MIN_PEAK_UT for why raising the
    floor instead silently deletes strong events.

    `truncated_start` / `truncated_end` mark an event touching a frame edge.
    Frames are contiguous (median inter-frame gap 21 ms, zero overlaps measured
    over 576 consecutive pairs), so a real pass that straddles a boundary is
    reported as two events, each flagged. They are marked rather than stitched
    because stitching needs state across requests, and ingest replicas are
    horizontally scaled with no shared memory — two replicas would each hold half
    a pass and neither could complete it.
    """
    import numpy as np

    X = np.asarray(X, dtype=float)
    Y = np.asarray(Y, dtype=float)
    n = min(len(X), len(Y))
    if n < 3 or rate_hz <= 0:
        return []
    X, Y = X[:n], Y[:n]

    win = max(3, int(baseline_s * rate_hz))
    win = min(win, n if n % 2 else n - 1) or 1
    if win % 2 == 0:
        win += 1

    def _med(a):
        if win >= n:
            return np.full(n, float(np.median(a)))
        pad = win // 2
        # REFLECT, not edge. Edge padding replicates whatever sits at the boundary
        # `pad` times over, so an excursion at the END of a frame fills its own
        # baseline window with its own elevated value and vanishes — and since
        # frames are contiguous, a pass straddling a frame boundary is exactly the
        # expected case, not a corner one. Reflect mirrors the neighbouring
        # interior instead, so the boundary is estimated from real samples.
        padded = np.pad(a, pad, mode="reflect")
        idx = np.arange(n)[:, None] + np.arange(win)[None, :]
        return np.median(padded[idx], axis=1)

    bx, by = _med(X), _med(Y)
    rx, ry = X - bx, Y - by                       # horizontal residual, body frame
    strength = np.hypot(rx, ry)

    over = strength >= threshold_ut
    if not over.any():
        return []

    # Run boundaries via the edges of the boolean mask.
    edges = np.flatnonzero(np.diff(np.concatenate(([False], over, [False]))))
    starts, stops = edges[0::2], edges[1::2]      # stop is exclusive

    ms_per = 1000.0 / rate_hz
    out: list[dict] = []
    for s, e in zip(starts, stops):
        dur_ms = (e - s) * ms_per
        if dur_ms < min_event_ms:
            continue
        seg = strength[s:e]
        if min_peak_ut > 0 and float(seg.max()) < min_peak_ut:
            continue                             # below the publish gate
        k = int(s + np.argmax(seg))              # peak sample, absolute index

        # Angle of the residual measured FROM the baseline field direction —
        # magnetic north as this device sees it — clockwise.
        nx, ny = bx[k], by[k]
        if math.hypot(nx, ny) <= 0:
            az = az_alt = None
        else:
            ang = math.degrees(math.atan2(
                rx[k] * ny - ry[k] * nx,          # cross -> east component
                rx[k] * nx + ry[k] * ny,          # dot   -> north component
            )) % 360.0
            az, az_alt = round(ang, 1), round((ang + 180.0) % 360.0, 1)

        out.append({
            "start_ms": int(captured_ms + s * ms_per),
            "duration_ms": int(round(dur_ms)),
            "peak_ut": round(float(seg.max()), 3),
            "azimuth_deg": az,
            "azimuth_alt_deg": az_alt,
            "ambiguous": True,
            "samples": int(e - s),
            "truncated_start": bool(s == 0),
            "truncated_end": bool(e == n),
        })
        if len(out) >= MAX_EVENTS_PER_FRAME:
            log.warning("mag anomaly: %d events in one frame, truncating", len(out))
            break
    return out


def build_docs(events: list[dict], *, sensor_id: str, monitor_id: str,
               site_norm: str = "", org: str = "", threshold_ut: float = NOISE_FLOOR_UT,
               detector: str = "mag-residual-v1") -> list[dict]:
    """Events -> Cosmos docs. Pure; the caller writes them.

    `id` is ``{sensor}:{start_ms}`` so a replayed or retried frame upserts over
    itself instead of duplicating an event. Partition key is /device_id, matching
    `soh_history` and `detections`, which keeps one sensor's timeline a
    single-partition range query.
    """
    docs = []
    for e in events:
        docs.append({
            "id": f"{sensor_id}:{e['start_ms']}",
            "device_id": sensor_id,          # partition key
            "monitor_id": monitor_id,
            "site_norm": site_norm,
            "org": org,
            "detector": detector,
            "start_ms": e["start_ms"],
            "duration_ms": e["duration_ms"],
            "peak_ut": e["peak_ut"],
            "azimuth_deg": e["azimuth_deg"],
            # A dipole gives an axis, not a direction — both ends are kept and
            # `ambiguous` says so, rather than committing to a coin flip.
            "azimuth_alt_deg": e["azimuth_alt_deg"],
            "ambiguous": e["ambiguous"],
            "north": "magnetic",             # no declination model; labelled raw
            "samples": e["samples"],
            "truncated_start": e["truncated_start"],
            "truncated_end": e["truncated_end"],
            "threshold_ut": threshold_ut,
        })
    return docs


class MagAnomalyWriter:
    """Best-effort Cosmos upsert. A failure is logged and swallowed — this is a
    derived signal, and the frame it came from is already durable in blob."""

    def __init__(self, container) -> None:
        self._c = container

    @property
    def enabled(self) -> bool:
        return self._c is not None

    def write(self, docs: list[dict]) -> int:
        if self._c is None or not docs:
            return 0
        wrote = 0
        for d in docs:
            try:
                self._c.upsert_item(d)
                wrote += 1
            except Exception as exc:  # noqa: BLE001
                log.warning("mag anomaly upsert failed for %s: %s", d.get("id"), exc)
        return wrote


def detect_and_build(body: bytes, manifest: dict, *, sensor_id: str,
                     monitor_id: str, site_norm: str = "", org: str = "",
                     threshold_ut: float = NOISE_FLOOR_UT,
                     baseline_s: float = BASELINE_S,
                     min_event_ms: int = MIN_EVENT_MS,
                     min_peak_ut: float = MIN_PEAK_UT) -> list[dict]:
    """decode -> gate -> detect -> docs. Synchronous; run it in a worker thread.

    Returns [] for any unusable frame. Never raises: every failure mode here is a
    reason to publish nothing, not a reason to fail the caller's request.

    UNPAIRED MONITOR => NOTHING IS PUBLISHED. `resolve_sensor` falls back to the
    monitor's own id when it cannot find the sensor, which is right for the FRAME
    (a frame under the wrong name is still recoverable; a dropped one is gone) but
    wrong for an EVENT. A mag anomaly is always attributed to the SENSOR, never to
    the Bench that reported it, so a monitor with no sensor has nothing to attribute
    to and the honest output is no document at all. Publishing under the Bench put
    161 unattributable docs in Cosmos (BENCH-082, BENCH-018 — one of them in Florida
    with no sensor within 11,000 km); they were deleted 2026-08-17 and this guard is
    what stops them coming back. The waveform is still archived either way.
    """
    if monitor_id and sensor_id == monitor_id:
        log.debug("mag anomaly: %s is an unpaired monitor; no sensor to attribute to",
                  sensor_id)
        return []

    try:
        X, Y, Z = decode_frame(body, manifest)
    except Exception as exc:  # noqa: BLE001
        log.warning("mag anomaly: decode failed for %s: %s", sensor_id, exc)
        return []

    ok, reason = frame_usable(X, Y, Z, manifest)
    if not ok:
        # Steady state for a broken sensor, so debug — EP0EA alone would otherwise
        # emit one warning per minute forever.
        log.debug("mag anomaly: %s unusable (%s)", sensor_id, reason)
        return []

    try:
        events = find_events(
            X, Y, Z,
            captured_ms=int(manifest.get("captured_ms") or 0),
            rate_hz=float(manifest.get("sample_rate") or 50.0),
            baseline_s=baseline_s, threshold_ut=threshold_ut,
            min_event_ms=min_event_ms, min_peak_ut=min_peak_ut)
    except Exception as exc:  # noqa: BLE001
        log.warning("mag anomaly: detect failed for %s: %s", sensor_id, exc)
        return []

    return build_docs(events, sensor_id=sensor_id, monitor_id=monitor_id,
                      site_norm=site_norm, org=org, threshold_ut=threshold_ut)
