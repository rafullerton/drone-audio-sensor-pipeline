"""Magnetometer frames: decode, and the bearing to an anomaly.

Verified against LIVE blobs on 2026-08-14 — 22 BENCH devices were already
emitting. Two things the written spec did not predict, both found in the data:

  * the FLAC bodies declare an UNKNOWN total-sample count, so the obvious
    `sf.read(BytesIO(body))` raises "array is too big" (libsndfile reports
    INT64_MAX frames) and an explicit frame count fails too, because soundfile
    seeks after each read and the stream is unseekable; and
  * the quiescent residual is ~0.3 µT median / 1.4 µT max across four stationary
    units, so a 0.3 µT threshold makes every single sample "detect".
"""

import gzip
import io
import math

import numpy as np
import pytest
import soundfile as sf

from admin.repos.mag import NOISE_FLOOR_UT, anomaly_bearing, decode_frame


def _planar_i16(x, y, z):
    return np.concatenate([np.asarray(a, dtype="<i2") for a in (x, y, z)])


def _flac_unknown_length(pcm):
    """A FLAC whose STREAMINFO says total-samples = 0, exactly like the real
    bodies — soundfile writes this for a stream it cannot seek back over."""
    buf = io.BytesIO()
    with sf.SoundFile(buf, "w", samplerate=50, channels=1, format="FLAC",
                      subtype="PCM_16") as f:
        f.write(np.asarray(pcm, dtype="int16"))
    raw = bytearray(buf.getvalue())
    i = raw.find(b"fLaC")
    si = i + 8
    packed = int.from_bytes(raw[si + 13:si + 18], "big")
    raw[si + 13:si + 18] = (packed & ~0xFFFFFFFFF).to_bytes(5, "big")   # length -> unknown
    return bytes(raw)


MAN = {"codec": "mag-i16-flac", "layout": "planar", "samples": 8, "scale": 0.01,
       "sample_rate": 50}


# --- decode --------------------------------------------------------------------

def test_a_declared_unknown_length_flac_still_decodes():
    """The bug that makes the obvious decode raise 'array is too big'."""
    x, y, z = [100] * 8, [-200] * 8, [300] * 8
    body = _flac_unknown_length(_planar_i16(x, y, z))
    with pytest.raises(Exception):
        sf.read(io.BytesIO(body), dtype="int16")      # the naive path
    X, Y, Z = decode_frame(body, MAN)                 # ours
    assert np.allclose(X, 1.0) and np.allclose(Y, -2.0) and np.allclose(Z, 3.0)


def test_the_gz_codec_is_supported_too():
    """`mag-i16-gz` is permanent, not a migration step — a handset whose FLAC
    encoder faults ships gzip indefinitely."""
    pcm = _planar_i16([1] * 4, [2] * 4, [3] * 4)
    X, Y, Z = decode_frame(gzip.compress(pcm.tobytes()),
                           {**MAN, "codec": "mag-i16-gz", "samples": 4})
    assert np.allclose(X, 0.01) and np.allclose(Y, 0.02) and np.allclose(Z, 0.03)


def test_interleaved_layout():
    pcm = np.array([1, 2, 3, 1, 2, 3], dtype="<i2")
    X, Y, Z = decode_frame(gzip.compress(pcm.tobytes()),
                           {**MAN, "codec": "mag-i16-gz", "layout": "interleaved",
                            "samples": 2})
    assert np.allclose(X, 0.01) and np.allclose(Y, 0.02) and np.allclose(Z, 0.03)


def test_scale_is_applied_from_the_manifest():
    pcm = _planar_i16([5000], [0], [0])
    X, _, _ = decode_frame(gzip.compress(pcm.tobytes()),
                           {**MAN, "codec": "mag-i16-gz", "samples": 1})
    assert X[0] == pytest.approx(50.0), "5000 LSB x 0.01 µT"


@pytest.mark.parametrize("bad", [{"codec": "mag-i16-wav"}, {"layout": "spiral"}])
def test_an_unknown_codec_or_layout_raises_rather_than_guessing(bad):
    """A silently mis-sliced axis looks exactly like real data."""
    pcm = _planar_i16([1], [2], [3])
    with pytest.raises(ValueError):
        decode_frame(gzip.compress(pcm.tobytes()),
                     {**MAN, "codec": "mag-i16-gz", "samples": 1, **bad})


def test_a_short_body_uses_what_decoded_rather_than_padding():
    """Real frames have come in short while the writer is being fixed; padding
    would invent samples."""
    pcm = _planar_i16([1] * 3, [2] * 3, [3] * 3)
    X, Y, Z = decode_frame(gzip.compress(pcm.tobytes()),
                           {**MAN, "codec": "mag-i16-gz", "samples": 100})
    assert len(X) == len(Y) == len(Z) == 3


# --- bearing --------------------------------------------------------------------

def _quiet(n=600, noise=0.25, seed=0):
    rng = np.random.default_rng(seed)
    return (np.full(n, 20.0) + rng.normal(0, noise, n),
            np.full(n, -40.0) + rng.normal(0, noise, n),
            np.full(n, 30.0) + rng.normal(0, noise, n))


def test_a_quiet_field_reports_no_bearing():
    """Four stationary units measured p50 0.31-0.35 µT and max 1.40; the default
    threshold sits above that, so a still sensor must produce nothing."""
    X, Y, Z = _quiet()
    rows = anomaly_bearing(X, Y, Z, rate_hz=50, baseline_s=4.0)
    assert all(r["bearing"] is None for r in rows)


def test_the_default_threshold_is_above_the_measured_noise():
    assert NOISE_FLOOR_UT > 1.4


def test_an_anomaly_produces_a_bearing_only_while_it_is_present():
    X, Y, Z = _quiet()
    X[300:360] += 6.0
    rows = anomaly_bearing(X, Y, Z, rate_hz=50, baseline_s=4.0)
    fired = [r["i"] for r in rows if r["bearing"] is not None]
    assert fired, "the injected event must be found"
    assert 290 <= min(fired) and max(fired) <= 370, "and stay inside it"


def test_every_bearing_carries_its_opposite_end():
    """A dipole gives an AXIS. Committing to one end would be a coin flip
    presented as a fact."""
    X, Y, Z = _quiet()
    Y[300:360] += 6.0
    for r in anomaly_bearing(X, Y, Z, rate_hz=50, baseline_s=4.0):
        if r["bearing"] is not None:
            assert r["ambiguous"] is True
            assert abs(((r["bearing_alt"] - r["bearing"]) % 360) - 180) < 1e-6


def test_bearing_is_measured_from_the_fields_own_north():
    """Nothing reports a device heading, so north comes from the baseline field
    itself — an anomaly ALONG the baseline reads ~0°, across it ~90°/270°."""
    n = 600
    bx, by = 20.0, 0.0                       # baseline points along +X = 'north'
    X, Y = np.full(n, bx), np.full(n, by)
    Z = np.full(n, 30.0)
    X[300:360] += 8.0                        # anomaly along north
    rows = anomaly_bearing(X, Y, Z, rate_hz=50, baseline_s=4.0)
    b = [r for r in rows if r["bearing"] is not None][10]
    assert min(b["bearing"], 360 - b["bearing"]) < 5.0

    X2, Y2 = np.full(n, bx), np.full(n, by)
    Y2[300:360] += 8.0                       # anomaly across it
    rows2 = anomaly_bearing(X2, Y2, Z, rate_hz=50, baseline_s=4.0)
    b2 = [r for r in rows2 if r["bearing"] is not None][10]
    assert abs(b2["bearing"] - 90.0) < 5.0 or abs(b2["bearing"] - 270.0) < 5.0


def test_a_higher_threshold_suppresses_a_weak_event():
    X, Y, Z = _quiet()
    X[300:360] += 2.0
    weak = anomaly_bearing(X, Y, Z, rate_hz=50, baseline_s=4.0, threshold_ut=1.5)
    strong = anomaly_bearing(X, Y, Z, rate_hz=50, baseline_s=4.0, threshold_ut=5.0)
    assert any(r["bearing"] is not None for r in weak)
    assert all(r["bearing"] is None for r in strong)


def test_empty_input_is_not_an_error():
    assert anomaly_bearing([], [], []) == []


# --- sensor heading -------------------------------------------------------------
# "If you find 60 seconds of stable data, use it to calculate a heading."
#
# ⚠ The heading does NOT rotate the anomaly bearing. `anomaly_bearing` already
# measures FROM the baseline field direction, so it is already north-referenced;
# turning it by the heading as well would double-count and put every ray wrong.
# What the heading does fix is the rotation SENSE: the signed angle is computed in
# the body XY plane, so a face-down sensor mirrors east for west.

from admin.repos.mag import HEADING_WINDOW_S, sensor_heading  # noqa: E402


def _field(heading_deg, n, *, incl_deg=45.0, noise=0.2, seed=1, total=50.0):
    """A level sensor whose +Y axis points `heading_deg` from magnetic north."""
    rng = np.random.default_rng(seed)
    h = math.radians(heading_deg)
    horiz = total * math.cos(math.radians(incl_deg))
    down = total * math.sin(math.radians(incl_deg))
    bx, by = -horiz * math.sin(h), horiz * math.cos(h)
    return (np.full(n, bx) + rng.normal(0, noise, n),
            np.full(n, by) + rng.normal(0, noise, n),
            np.full(n, -down) + rng.normal(0, noise, n))     # face-up: field reads -Z


@pytest.mark.parametrize("want", [0.0, 45.0, 90.0, 180.0, 270.0, 315.0])
def test_heading_recovers_a_known_orientation(want):
    X, Y, Z = _field(want, int(HEADING_WINDOW_S * 50) + 200)
    h = sensor_heading(X, Y, Z, rate_hz=50)
    assert h is not None
    assert min(abs(h["heading"] - want), 360 - abs(h["heading"] - want)) < 3.0


def test_less_than_the_window_yields_nothing():
    """60 s at 50 Hz is 3000 samples — a shorter capture cannot answer."""
    X, Y, Z = _field(30.0, 1000)
    assert sensor_heading(X, Y, Z, rate_hz=50) is None


def test_an_unstable_sensor_yields_nothing():
    """A sensor being carried has no fixed heading; inventing one would point the
    map wrongly with no warning."""
    n = int(HEADING_WINDOW_S * 50) + 200
    X, Y, Z = _field(30.0, n)
    spin = np.linspace(0, 6 * math.pi, n)
    X = X + 25 * np.cos(spin)
    Y = Y + 25 * np.sin(spin)
    assert sensor_heading(X, Y, Z, rate_hz=50) is None


def test_a_window_containing_an_anomaly_is_not_stable_enough():
    n = int(HEADING_WINDOW_S * 50)
    X, Y, Z = _field(30.0, n)
    X = X + 40.0 * np.exp(-((np.arange(n) - n / 2) ** 2) / (2 * (n / 8) ** 2))
    assert sensor_heading(X, Y, Z, rate_hz=50) is None


def test_a_level_sensor_resolves_its_attitude_and_sense():
    """Earth's field dips DOWN ~45-50° here, so a LEVEL device reads a strongly
    signed inclination and the vertical axis does tell face-up from face-down."""
    n = int(HEADING_WINDOW_S * 50) + 200
    up = sensor_heading(*_field(30.0, n), rate_hz=50)
    dx, dy, dz = _field(30.0, n)
    down = sensor_heading(dx, dy, -dz, rate_hz=50)          # flip the vertical
    assert up["attitude"] == "face-up" and up["flip"] == 1 and up["sense_trusted"]
    assert down["attitude"] == "face-down" and down["flip"] == -1 and down["sense_trusted"]


def test_a_tilted_mount_does_NOT_get_its_sense_flipped():
    """Measured on the live fleet: inclination came back -8°, -9°, -12°, -23° on
    real sensors, which is impossible at 30°N and means those units are mounted on
    edge — body Z near-horizontal, carrying no attitude information. Flipping on
    that evidence would mirror east for west on four of six sensors."""
    n = int(HEADING_WINDOW_S * 50) + 200
    # on-edge: almost all the field in the body XY plane, little on Z
    X, Y, Z = _field(30.0, n, incl_deg=8.0)
    h = sensor_heading(X, Y, Z, rate_hz=50)
    assert h is not None
    assert h["attitude"] == "tilted"
    assert h["flip"] == 1, "leave the sense alone when the geometry cannot say"
    assert h["sense_trusted"] is False, "and say that it is unverified"


def test_it_reports_how_good_the_fix_was():
    """A heading with no quality attached invites trusting a bad one."""
    h = sensor_heading(*_field(120.0, int(HEADING_WINDOW_S * 50) + 200), rate_hz=50)
    assert h["north"] == "magnetic"
    assert h["dir_std_deg"] < 3.0 and h["resid_p95_ut"] <= NOISE_FLOOR_UT
    assert 30 < h["field_ut"] < 70 and 30 < h["inclination_deg"] < 60
    assert h["window_s"] == HEADING_WINDOW_S


# --- long windows ---------------------------------------------------------------
# "Up to an hour on the waveform." Frames are ~3090 samples ≈ 62 s each, so an hour
# is ~58 frames ≈ 180 000 samples per axis — several MB of JSON for a plot a few
# hundred pixels wide.

from admin.repos.mag import MAX_PLOT_POINTS, decimate, decimate_bearings  # noqa: E402


def test_a_short_trace_is_untouched():
    assert decimate([1.0, 2.0, 3.0]) == [1.0, 2.0, 3.0]


def test_an_hour_is_cut_to_something_a_plot_can_hold():
    hour = list(np.random.default_rng(0).normal(50, 1, 180_000))
    out = decimate(hour)
    assert len(out) <= MAX_PLOT_POINTS + 2
    assert len(out) < len(hour) / 20


def test_decimation_keeps_the_envelope_not_just_every_nth_sample():
    """A brief spike is the one feature the page exists to show; stride-sampling
    would drop it between the samples it kept."""
    flat = [50.0] * 180_000
    flat[123_456] = 400.0                      # a single-sample excursion
    out = decimate(flat)
    assert max(out) == 400.0, "the spike must survive"


def test_the_envelope_keeps_min_and_max_in_time_order():
    """Emitting them out of order would make the line zig-zag against the data."""
    ramp = list(range(10_000))
    out = decimate(ramp, keep=100)
    assert out == sorted(out), "a monotonic input must stay monotonic"


def test_bearing_decimation_never_drops_a_detection():
    """Averaging or striding the bearing series would silently lose a short pass."""
    rows = [{"i": i, "t_s": i / 50, "bearing": None, "bearing_alt": None,
             "strength": 0.1, "ambiguous": True} for i in range(180_000)]
    rows[99_000] = {"i": 99_000, "t_s": 1980.0, "bearing": 212.0,
                    "bearing_alt": 32.0, "strength": 9.9, "ambiguous": True}
    out = decimate_bearings(rows)
    assert len(out) <= MAX_PLOT_POINTS + 1
    kept = [r for r in out if r["bearing"] is not None]
    assert len(kept) == 1 and kept[0]["strength"] == 9.9


def test_the_strongest_sample_in_a_bucket_wins():
    rows = [{"i": i, "t_s": 0, "bearing": float(i), "bearing_alt": 0.0,
             "strength": float(i), "ambiguous": True} for i in range(10_000)]
    out = decimate_bearings(rows, keep=10)
    assert out[0]["strength"] == max(r["strength"] for r in rows[:1000])


# --- events -----------------------------------------------------------------
# Measured against live passes reported on 2026-08-14: peaks 2.46-2.71 µT lasting
# 0.16-0.36 s, i.e. 8-18 samples at 50 Hz. Two independent reasons such an event
# was invisible on the waveform:
#   VERTICAL — the raw axes autoscale to a 37-105 µT span (their DC levels differ
#     by tens of µT), so 2.7 µT is ~6-17 px of a 230 px canvas.
#   HORIZONTAL — 18 samples inside an hour decimated to ~4000 points is ONE pixel.
# The residual view fixes the first. Only a list fixes the second.

from admin.repos.mag import events, field_residual  # noqa: E402


def _rows(fire_at, count, strength=2.7, n=3000):
    out = []
    for i in range(n):
        on = fire_at <= i < fire_at + count
        out.append({"i": i, "t_s": i / 50, "strength": strength if on else 0.1,
                    "bearing": 315.6 if on else None,
                    "bearing_alt": 135.6 if on else None, "ambiguous": True})
    return out


def test_a_contiguous_run_becomes_one_event():
    evs = events(_rows(1000, 18), rate_hz=50, t0_ms=1_786_000_000_000)
    assert len(evs) == 1
    assert evs[0]["samples"] == 18
    assert evs[0]["dur_s"] == 0.36, "matches the live 0.36 s pass"
    assert evs[0]["peak_ut"] == 2.7


def test_separate_passes_stay_separate():
    rows = _rows(500, 10)
    for i in range(2000, 2012):
        rows[i] = {**rows[i], "strength": 2.5, "bearing": 90.0, "bearing_alt": 270.0}
    assert len(events(rows, rate_hz=50)) == 2


def test_events_are_strongest_first():
    rows = _rows(500, 8, strength=1.8)
    for i in range(2000, 2018):
        rows[i] = {**rows[i], "strength": 2.71, "bearing": 315.6, "bearing_alt": 135.6}
    evs = events(rows, rate_hz=50)
    assert [e["peak_ut"] for e in evs] == [2.71, 1.8]


def test_the_bearing_reported_is_the_one_at_the_peak():
    """The strongest sample is the best-conditioned direction estimate — its
    residual is furthest above the noise."""
    rows = _rows(1000, 5, strength=1.6)
    rows[1002] = {**rows[1002], "strength": 4.0, "bearing": 42.0, "bearing_alt": 222.0}
    e = events(rows, rate_hz=50)[0]
    assert e["peak_ut"] == 4.0 and e["bearing"] == 42.0


def test_event_time_is_absolute():
    e = events(_rows(1000, 18), rate_hz=50, t0_ms=1_786_000_000_000)[0]
    assert e["t_ms"] == 1_786_000_000_000 + int(1000 / 50 * 1000)


def test_a_quiet_window_has_no_events():
    assert events(_rows(0, 0), rate_hz=50) == []


# --- residual view ----------------------------------------------------------

def test_the_residual_removes_the_dc_offset_that_hides_an_anomaly():
    """Raw: a 2.7 µT bump on axes sitting at +20/-40/+30 is a few percent of the
    autoscaled span. Residual: it is the whole signal."""
    n = 3000
    X = np.full(n, 20.0); Y = np.full(n, -40.0); Z = np.full(n, 30.0)
    X[1500:1518] += 2.7
    raw_span = max(X.max(), Y.max(), Z.max()) - min(X.min(), Y.min(), Z.min())
    rx, ry, rz, s = field_residual(X, Y, Z, rate_hz=50, baseline_s=10.0)
    res_span = max(rx.max(), ry.max(), rz.max()) - min(rx.min(), ry.min(), rz.min())
    assert raw_span > 60, "the raw view is dominated by DC offsets"
    assert res_span < 6, "the residual view is dominated by the anomaly"
    assert 230 * 2.7 / raw_span < 12, "under ~12 px of 230 raw"
    assert 230 * 2.7 / res_span > 100, "over 100 px of 230 as residual"


def test_the_residual_uses_the_same_baseline_as_the_bearing():
    """View and detection must not disagree about what the baseline was."""
    n = 3000
    X = np.full(n, 20.0); Y = np.full(n, -40.0); Z = np.full(n, 30.0)
    X[1500:1518] += 2.7
    _, _, _, s = field_residual(X, Y, Z, rate_hz=50, baseline_s=10.0)
    rows = anomaly_bearing(X, Y, Z, rate_hz=50, baseline_s=10.0)
    assert abs(max(s) - max(r["strength"] for r in rows)) < 1e-6


# --- concurrent blob reads -------------------------------------------------
# An hour of frames is ~58 manifests + ~58 FLAC bodies. Fetched one at a time
# that is seconds of pure round-trip latency and the page looks hung, so they
# are gathered concurrently. Order is the part that can corrupt data silently:
# the caller concatenates frames into ONE continuous series, so a shuffled
# result splices the signal out of time order and invents discontinuities.

def test_gather_returns_results_in_input_order_not_completion_order():
    import asyncio

    from admin.repos.mag import MagRepo

    repo = MagRepo.__new__(MagRepo)          # no config needed for _gather

    async def slow_for_early_items(i):
        # Earliest items finish LAST; completion order is the reverse of input.
        await asyncio.sleep((10 - i) / 1000)
        return i

    got = asyncio.run(repo._gather(slow_for_early_items, list(range(10))))
    assert got == list(range(10)), "results must follow input order, not completion"


def test_gather_bounds_how_many_reads_are_open_at_once():
    """A wide window must not open one socket per blob."""
    import asyncio

    from admin.repos.mag import MagRepo

    repo = MagRepo.__new__(MagRepo)
    live, peak = 0, 0

    async def track(_):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0.001)
        live -= 1
        return None

    asyncio.run(repo._gather(track, list(range(200)), limit=16))
    assert peak <= 16, f"opened {peak} concurrent reads, limit was 16"


def test_gather_on_an_empty_list_does_no_work():
    import asyncio

    from admin.repos.mag import MagRepo

    repo = MagRepo.__new__(MagRepo)

    async def boom(_):  # pragma: no cover - must never run
        raise AssertionError("should not be called for an empty input")

    assert asyncio.run(repo._gather(boom, [])) == []


# --- window selection ------------------------------------------------------
# Frames are ~62 s long (duration_ms ~61639 on live blobs). Selecting on
# captured_ms alone means a 1-minute window usually matches NOTHING, because it
# rarely contains a frame's start even though a frame covers all of it. That is
# what made the page's own default view come up empty.

def _man(captured_ms, duration_ms=61639, **kw):
    m = {"captured_ms": captured_ms, "duration_ms": duration_ms,
         "sample_rate": 50, "samples": 3083}
    m.update(kw)
    return m


def test_frame_length_prefers_the_declared_duration():
    from admin.repos.mag import _frame_ms
    assert _frame_ms(_man(0, duration_ms=61639)) == 61639


def test_frame_length_falls_back_to_samples_over_rate():
    from admin.repos.mag import _frame_ms
    assert _frame_ms(_man(0, duration_ms=0, samples=3083, sample_rate=50)) == 61660


def test_frame_length_is_zero_when_the_manifest_says_nothing():
    from admin.repos.mag import _frame_ms
    assert _frame_ms({"captured_ms": 1}) == 0


def _overlaps(m, start_ms, end_ms):
    """The predicate `frames()` applies, isolated."""
    from admin.repos.mag import _frame_ms
    t = int(m.get("captured_ms") or 0)
    return not (t + _frame_ms(m) < start_ms or t > end_ms)


def test_a_frame_that_starts_before_the_window_but_covers_it_is_kept():
    """The regression: a 62 s frame beginning 30 s before a 60 s window."""
    win_start, win_end = 1_000_000, 1_060_000
    m = _man(win_start - 30_000)
    assert m["captured_ms"] < win_start, "starts outside — the old test dropped it"
    assert _overlaps(m, win_start, win_end)


def test_a_frame_entirely_before_the_window_is_dropped():
    win_start, win_end = 1_000_000, 1_060_000
    assert not _overlaps(_man(win_start - 200_000), win_start, win_end)


def test_a_frame_entirely_after_the_window_is_dropped():
    win_start, win_end = 1_000_000, 1_060_000
    assert not _overlaps(_man(win_end + 1), win_start, win_end)


def test_a_frame_touching_the_windows_first_instant_is_kept():
    win_start, win_end = 1_000_000, 1_060_000
    m = _man(win_start - 61_639)                 # ends exactly at win_start
    assert _overlaps(m, win_start, win_end)


def test_a_minute_of_continuous_frames_always_yields_one():
    """Tile 62 s frames and slide a 60 s window: never empty, at any offset."""
    t0 = 1_700_000_000_000
    frames = [_man(t0 + i * 61_639) for i in range(20)]
    for off in range(0, 61_639 * 15, 3_000):
        s = t0 + off
        hit = [m for m in frames if _overlaps(m, s, s + 60_000)]
        assert hit, f"window at +{off} ms found no frame"


# --- time axis -------------------------------------------------------------
# Frames are concatenated into ONE series, so the only way back to wall-clock is
# per-frame. Two live devices (EJ0E0, EP0F9) miss drains: their frames span
# 17-29 min and hit the 30000-sample ring cap, so the samples are NOT uniformly
# spaced across duration_ms. Timing by a single ramp off the first frame put
# every later event minutes out of true.

def _healthy(ms, n=3083):
    return {"captured_ms": ms, "duration_ms": 61639, "samples": n, "sample_rate": 50}


def _late_drain_uniform(ms):
    """EP0F9 481.5 s / 24077 samples: long, but exactly 50 Hz — safe to plot."""
    return {"captured_ms": ms, "duration_ms": 481540, "samples": 24077, "sample_rate": 50}


def _gapped(ms):
    """EP0F9 1123.9 s / 30000 samples (ring cap) = 26.7 Hz implied."""
    return {"captured_ms": ms, "duration_ms": 1123900, "samples": 30000,
            "sample_rate": 50, "dropped_samples": 26195}


def test_a_healthy_frame_is_not_flagged():
    from admin.repos.mag import frame_is_gapped
    assert not frame_is_gapped(_healthy(0))


def test_a_long_but_uniform_frame_is_not_flagged():
    """Length alone is not the tell — a late drain that lost nothing is fine."""
    from admin.repos.mag import frame_is_gapped, implied_rate
    assert round(implied_rate(_late_drain_uniform(0)), 1) == 50.0
    assert not frame_is_gapped(_late_drain_uniform(0))


def test_a_frame_whose_count_disagrees_with_its_span_is_flagged():
    from admin.repos.mag import frame_is_gapped, implied_rate
    assert round(implied_rate(_gapped(0)), 1) == 26.7
    assert frame_is_gapped(_gapped(0))


def test_a_manifest_without_duration_is_not_guessed_at():
    from admin.repos.mag import frame_is_gapped
    assert not frame_is_gapped({"captured_ms": 1, "sample_rate": 50})


def test_each_sample_is_timed_from_its_own_frame():
    from admin.repos.mag import frame_segments, sample_time_ms
    t0 = 1_700_000_000_000
    mans = [_healthy(t0), _healthy(t0 + 61_660), _healthy(t0 + 123_320)]
    segs = frame_segments(mans, [3083, 3083, 3083])
    assert sample_time_ms(segs, 0) == t0
    assert sample_time_ms(segs, 3083) == t0 + 61_660        # frame 2, sample 0
    assert sample_time_ms(segs, 3083 + 50) == t0 + 61_660 + 1000


def test_a_gapped_frame_does_not_displace_the_frames_after_it():
    """The regression: one bad frame used to drag every later timestamp."""
    from admin.repos.mag import frame_segments, sample_time_ms
    t0 = 1_700_000_000_000
    after = t0 + 1_123_900
    segs = frame_segments([_gapped(t0), _healthy(after)], [30000, 3083])
    # The frame AFTER the gapped one starts exactly when its manifest says.
    assert sample_time_ms(segs, 30000) == after
    # Under the old single-ramp model it would have landed at 30000/50 = 600 s
    # past t0 — 523.9 s (nearly 9 minutes) early.
    assert t0 + 600_000 != sample_time_ms(segs, 30000)


def test_samples_inside_a_gapped_frame_are_marked_approximate():
    from admin.repos.mag import frame_segments, sample_is_approx
    t0 = 1_700_000_000_000
    segs = frame_segments([_gapped(t0), _healthy(t0 + 1_123_900)], [30000, 3083])
    assert sample_is_approx(segs, 10_000)
    assert not sample_is_approx(segs, 30_000)


def test_segments_skip_frames_that_decoded_to_nothing():
    from admin.repos.mag import frame_segments
    t0 = 1_700_000_000_000
    segs = frame_segments([_healthy(t0), _healthy(t0 + 61_660)], [3083, 0])
    assert len(segs) == 1


def test_events_take_their_time_from_the_segments_when_given():
    from admin.repos.mag import events, frame_segments
    t0 = 1_700_000_000_000
    segs = frame_segments([_gapped(t0), _healthy(t0 + 1_123_900)], [30000, 3083])
    rows = [{"i": i, "bearing": None, "bearing_alt": None, "strength": 0.0}
            for i in range(30_010)]
    for i in (30_005, 30_006):                      # an event in the CLEAN frame
        rows[i] = {"i": i, "bearing": 90.0, "bearing_alt": 270.0, "strength": 3.0}
    ev = events(rows, rate_hz=50.0, t0_ms=t0, segs=segs)
    assert len(ev) == 1
    assert ev[0]["t_ms"] == t0 + 1_123_900 + int(5 / 50 * 1000)
    assert ev[0]["t_approx"] is False


def test_events_still_work_without_segments():
    """Back-compat: the old single-ramp path stays available."""
    from admin.repos.mag import events
    rows = [{"i": 0, "bearing": 90.0, "bearing_alt": 270.0, "strength": 3.0}]
    ev = events(rows, rate_hz=50.0, t0_ms=1_700_000_000_000)
    assert ev[0]["t_ms"] == 1_700_000_000_000


# --- a dead sensor must not read as a calm one -----------------------------
# EP0EA is railed: every sample on all three axes pinned at the int16 limit,
# |B| = 567.55 = sqrt(3)*327.67, which is the rail magnitude and not a field.
# Constant input means baseline == signal, so the residual is exactly zero and
# every field-level check reports "the field is quiet" — the reassuring answer.
# Worse, zero variance is the CALMEST possible window, so the dead sensor
# out-scored every working one and got a confident heading (135.0, dir_std -0.0).

RAIL = 327.67


def _railed_field(n=3000):
    return ([RAIL] * n, [-RAIL] * n, [RAIL] * n)


def _frozen_field(n=3000, value=12.5):
    """A driver stuck MID-SCALE — passes a rail-only test."""
    import random
    rng = random.Random(7)
    live = [20.0 + rng.gauss(0, 0.3) for _ in range(n)]
    return (live, [value] * n, live)


def _healthy_field(n=3000, offset=0.0):
    import random
    rng = random.Random(3)
    return ([offset + 20 + rng.gauss(0, 0.3) for _ in range(n)],
            [offset - 40 + rng.gauss(0, 0.3) for _ in range(n)],
            [offset + 30 + rng.gauss(0, 0.3) for _ in range(n)])


def test_a_railed_sensor_is_reported_broken():
    from admin.repos.mag import field_health
    h = field_health(*_railed_field())
    assert not h["ok"] and h["state"] == "railed"
    assert h["railed_axes"] == ["x", "y", "z"]
    assert "not a field" in h["detail"]


def test_a_frozen_axis_is_caught_even_though_it_is_nowhere_near_the_rail():
    from admin.repos.mag import field_health
    h = field_health(*_frozen_field())
    assert not h["ok"] and h["state"] == "frozen"
    assert h["frozen_axes"] == ["y"]


def test_a_healthy_sensor_is_not_flagged():
    from admin.repos.mag import field_health
    assert field_health(*_healthy_field())["ok"]


def test_a_large_hard_iron_offset_is_not_a_fault():
    """EP0E5 (69.9 uT) and GW0DD (87.2 uT) are WORKING sensors sitting well off
    zero. Flagging on magnitude would call them broken."""
    from admin.repos.mag import field_health
    for offset in (69.9, 87.2, -70.0):
        assert field_health(*_healthy_field(offset=offset))["ok"], f"offset {offset} flagged"


def test_brief_clipping_is_data_not_a_fault():
    """A real ferrous mass close to the sensor DOES clip a few samples."""
    from admin.repos.mag import field_health
    x, y, z = _healthy_field()
    for i in range(10):                      # 10 of 3000 = 0.33%
        x[100 + i] = RAIL
    assert field_health(x, y, z)["ok"]


def test_sustained_clipping_is_a_fault():
    from admin.repos.mag import field_health
    x, y, z = _healthy_field()
    for i in range(300):                     # 10% — no longer a passing mass
        x[100 + i] = RAIL
    assert not field_health(x, y, z)["ok"]


def test_the_rail_threshold_follows_the_manifest_scale():
    """The rail is 32767 COUNTS — in µT that is 327.67 at the usual 0.01 scale
    but 3276.7 at 0.1, so the same reading means different things."""
    from admin.repos.mag import field_health
    import random
    rng = random.Random(11)
    # Moves by a whole count at BOTH scales, so nothing here can be called
    # frozen and only the rail test is in play. (0.01 µT of wobble is genuinely
    # sub-count at 0.1 µT/LSB, which is why the frozen check is scale-aware.)
    at_rail = [327.7 if i % 2 else 327.5 for i in range(3000)]
    normal = [327.0 + rng.gauss(0, 0.3) for _ in range(3000)]
    assert field_health(at_rail, normal, normal, scale=0.01)["state"] == "railed"
    # Identical numbers at a coarser scale are a perfectly ordinary field.
    assert field_health(at_rail, normal, normal, scale=0.1)["ok"]


def test_a_railed_sensor_gets_no_heading():
    """The regression: constant data scored as the calmest window in the fleet."""
    from admin.repos.mag import sensor_heading
    x, y, z = _railed_field(n=4000)
    assert sensor_heading(x, y, z, rate_hz=50.0) is None


def test_a_frozen_sensor_gets_no_heading():
    from admin.repos.mag import sensor_heading
    x, y, z = _frozen_field(n=4000)
    assert sensor_heading(x, y, z, rate_hz=50.0) is None


def test_a_healthy_sensor_still_gets_its_heading():
    """The guard must not cost working sensors their heading.

    A real stationary sensor is never perfectly still: the measured noise floor
    is p50 0.31 µT, which at 0.01 µT/LSB is ~31 counts of movement per sample.
    Verified against the fleet — all 8 healthy sensors still solve a heading.
    """
    from admin.repos.mag import field_health, sensor_heading
    x, y, z = _healthy_field(n=4000)
    assert field_health(x, y, z)["ok"]
    h = sensor_heading(x, y, z, rate_hz=50.0)
    assert h is not None and 0 <= h["heading"] < 360


def test_health_reports_per_axis_evidence():
    """The verdict has to be checkable — 1 distinct value is the proof."""
    from admin.repos.mag import field_health
    h = field_health(*_railed_field())
    assert h["axes"]["x"]["distinct"] == 1
    assert h["axes"]["x"]["ptp_ut"] == 0.0
    assert h["axes"]["x"]["rail_fraction"] == 1.0


def test_empty_input_is_not_called_broken():
    from admin.repos.mag import field_health
    assert field_health([], [], [])["ok"]
