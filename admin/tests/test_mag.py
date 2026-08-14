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

from admin.repos.mag import (NOISE_FLOOR_UT, anomaly_bearing, decode_frame,
                             frame_health)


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
    itself — an anomaly ALONG the baseline reads ~0°, across it ~90°/270°.

    The axes carry the sensor's own noise. They were dead flat when this test was
    written, which `frame_health` now (correctly) calls a stuck sensor: at
    0.01 µT/LSB the noise floor is ~30 LSB, so a live axis cannot hold a constant.
    The noise is what makes the fixture a magnetometer rather than a constant, and
    the geometry under test is unchanged.
    """
    n = 600
    rng = np.random.default_rng(7)
    bx, by = 20.0, 0.0                       # baseline points along +X = 'north'
    X = np.full(n, bx) + rng.normal(0, 0.25, n)
    Y = np.full(n, by) + rng.normal(0, 0.25, n)
    Z = np.full(n, 30.0) + rng.normal(0, 0.25, n)
    X[300:360] += 8.0                        # anomaly along north
    rows = anomaly_bearing(X, Y, Z, rate_hz=50, baseline_s=4.0)
    b = [r for r in rows if r["bearing"] is not None][10]
    assert min(b["bearing"], 360 - b["bearing"]) < 5.0

    X2 = np.full(n, bx) + rng.normal(0, 0.25, n)
    Y2 = np.full(n, by) + rng.normal(0, 0.25, n)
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


# --- broken sensors ------------------------------------------------------------
#
# EP0EA (monitor BENCH-045) went dead on 2026-08-14 in the way that reads BEST:
# every sample on all three axes pinned at the int16 rail. Constant samples mean a
# zero residual, so the bearing maths runs cleanly and reports a quiet field. These
# tests pin the distinction the page depends on — a broken sensor and a calm one
# must never render the same.

RAIL_HI, RAIL_LO = 32767 * 0.01, -32768 * 0.01


def _railed(n=600):
    """EP0EA exactly as it appears in the archive: x/y at the low rail, z at the
    high rail, zero variance."""
    return (np.full(n, RAIL_LO), np.full(n, RAIL_LO), np.full(n, RAIL_HI))


def test_a_healthy_sensor_is_not_flagged():
    assert frame_health(*_quiet())["ok"] is True


def test_the_railed_sensor_is_flagged_broken():
    h = frame_health(*_railed())
    assert h["ok"] is False
    assert h["reason"] == "railed"
    assert h["railed_fraction"] == 1.0
    assert set(h["flat_axes"]) == {"x", "y", "z"}


def test_railed_data_decodes_to_the_rail_magnitude_not_a_field():
    """567.6 µT looks like a strong field until you notice it is exactly
    sqrt(3)*327.67 — the magnitude you get when all three axes are pinned."""
    X, Y, Z = _railed()
    b = float(np.sqrt(X[0] ** 2 + Y[0] ** 2 + Z[0] ** 2))
    assert abs(b - math.sqrt(3) * 327.67) < 0.1
    assert b > 65.0                                    # outside Earth's range


def test_the_railed_sensor_gets_NO_bearings_rather_than_quiet_ones():
    """THE REGRESSION THIS FILE EXISTS FOR. Before the health check this returned
    600 rows of bearing=None, which the page rendered as 'the field is quiet'."""
    rows = anomaly_bearing(*_railed(), rate_hz=50, baseline_s=4.0)
    assert rows == []


def test_a_quiet_sensor_still_returns_rows_so_the_two_are_distinguishable():
    """The other half of the contract: quiet must NOT look broken. Same empty
    bearing set, but rows are present — that is what separates the two states."""
    rows = anomaly_bearing(*_quiet(), rate_hz=50, baseline_s=4.0)
    assert len(rows) == 600
    assert all(r["bearing"] is None for r in rows)


def test_a_stuck_axis_that_is_not_at_the_rail_is_still_broken():
    """A frozen driver holds a plausible mid-scale value. Zero variance is the
    tell: at 0.01 µT/LSB the noise floor is ~30x the LSB, so a live sensor cannot
    hold a constant across a full second."""
    X, Y, Z = _quiet()
    Y[:] = -40.0
    h = frame_health(X, Y, Z)
    assert h["ok"] is False and h["reason"] == "flatlined" and h["flat_axes"] == ["y"]


def test_a_briefly_clipped_transient_is_kept_not_condemned():
    """A real ferrous mass CAN drive an axis into the rail for a few samples. That
    is data with a clipped peak, not a dead part — it must still produce bearings."""
    X, Y, Z = _quiet()
    X[300:302] = RAIL_HI                     # 2/600 = 0.3%, under the 1% bar
    h = frame_health(X, Y, Z)
    assert h["ok"] is True
    assert anomaly_bearing(X, Y, Z, rate_hz=50, baseline_s=4.0) != []


def test_health_is_computed_even_when_the_caller_forgets_to_pass_it():
    """No caller can skip the check by omitting the argument."""
    assert anomaly_bearing(*_railed(), rate_hz=50) == []


def test_a_window_too_short_to_judge_is_not_condemned():
    """A flat run of a few samples proves nothing; don't cry broken on it."""
    assert frame_health(np.full(10, 20.0), np.full(10, -40.0), np.full(10, 30.0))["ok"] is True


def test_empty_input_is_healthy_not_broken():
    assert frame_health([], [], [])["ok"] is True
