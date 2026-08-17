"""Magnetometer anomaly events: detection, the gates, and the Cosmos docs.

The gates carry most of the weight here. Every one of them exists because a LIVE
sensor produced data that looks perfectly healthy and is not: EP0EA rails on all
three axes while reporting dropped_samples=0 / observed_hz=50, and EJ0E0 / EP0F9
miss drains and emit 17-29 minute frames whose samples are not evenly spaced.
Both would otherwise publish confident, wrong events.
"""

import gzip
import io

import numpy as np
import pytest
import soundfile as sf

from ingest.mag_anomaly import (MIN_EVENT_MS, NOISE_FLOOR_UT, build_docs,
                                decode_frame, detect_and_build, find_events,
                                frame_usable)

RATE = 50.0
T0 = 1_770_000_000_000


def _quiet(n=1500, seed=0):
    """A still sensor: a real offset plus its own noise. Matches the measured
    quiescent residual (p50 ~0.33 uT, max ~1.4)."""
    rng = np.random.default_rng(seed)
    return (np.full(n, 20.0) + rng.normal(0, 0.25, n),
            np.full(n, -40.0) + rng.normal(0, 0.25, n),
            np.full(n, 30.0) + rng.normal(0, 0.25, n))


def _pass(X, at, width=60, amp=9.0):
    """A PHYSICALLY shaped pass: a raised-cosine bump, not a rectangular step.

    A ferrous mass moving at vehicle speed changes the field smoothly over seconds.
    Measured on the one confirmed real event (EP0E5, 9.05 uT) the largest change
    between two samples 20 ms apart was 0.55 uT — SMALLER than the same device's
    healthy control frame. A rectangular pulse would imply the whole mass appearing
    between two samples, which is exactly the splice artifact `MAX_STEP_UT` rejects.
    """
    w = np.hanning(width)          # full window: zero at BOTH ends, no end-step
    X[at:at + width] += amp * (w / w.max())
    return X


def _man(n, **kw):
    m = {"codec": "mag-i16-flac", "layout": "planar", "samples": n, "scale": 0.01,
         "sample_rate": RATE, "captured_ms": T0,
         "duration_ms": int((n - 1) * 1000 / RATE)}
    m.update(kw)
    return m


def _planar_gz(X, Y, Z, scale=0.01):
    pcm = np.concatenate([np.rint(np.asarray(a) / scale).astype("<i2") for a in (X, Y, Z)])
    return gzip.compress(pcm.tobytes())


def _planar_flac_unknown_len(X, Y, Z, scale=0.01):
    """A FLAC whose STREAMINFO declares total-samples = 0, exactly like the real
    device bodies — the case that makes a naive sf.read raise 'array is too big'."""
    pcm = np.concatenate([np.rint(np.asarray(a) / scale).astype("int16") for a in (X, Y, Z)])
    buf = io.BytesIO()
    with sf.SoundFile(buf, "w", samplerate=50, channels=1, format="FLAC",
                      subtype="PCM_16") as f:
        f.write(pcm)
    raw = bytearray(buf.getvalue())
    i = raw.find(b"fLaC")
    si = i + 8
    packed = int.from_bytes(raw[si + 13:si + 18], "big")
    raw[si + 13:si + 18] = (packed & ~0xFFFFFFFFF).to_bytes(5, "big")
    return bytes(raw)


# --- decode --------------------------------------------------------------------

def test_unknown_length_flac_decodes():
    X, Y, Z = _quiet(300)
    body = _planar_flac_unknown_len(X, Y, Z)
    with pytest.raises(Exception):
        sf.read(io.BytesIO(body), dtype="int16")          # the naive path
    dx, dy, dz = decode_frame(body, _man(300))            # ours
    assert np.allclose(dx, X, atol=0.01) and np.allclose(dz, Z, atol=0.01)


def test_gz_codec_decodes_too():
    X, Y, Z = _quiet(200)
    dx, _, _ = decode_frame(_planar_gz(X, Y, Z), _man(200, codec="mag-i16-gz"))
    assert np.allclose(dx, X, atol=0.01)


def test_unknown_codec_raises_rather_than_guessing():
    with pytest.raises(ValueError):
        decode_frame(b"whatever", _man(10, codec="mag-i16-cbor"))


# --- the gates -----------------------------------------------------------------

def test_a_healthy_sensor_is_usable():
    X, Y, Z = _quiet()
    assert frame_usable(X, Y, Z, _man(len(X))) == (True, "")


def test_railed_sensor_is_rejected():
    """EP0EA: every sample at the int16 rail on all three axes."""
    n = 600
    hi, lo = 32767 * 0.01, -32768 * 0.01
    ok, reason = frame_usable(np.full(n, lo), np.full(n, lo), np.full(n, hi), _man(n))
    assert ok is False and reason.startswith("railed")


def test_railed_sensor_publishes_no_events():
    """THE ONE THAT MATTERS. Railed samples are CONSTANT, so the residual is
    exactly zero and a naive detector reports a beautifully quiet site forever."""
    n = 600
    hi, lo = 32767 * 0.01, -32768 * 0.01
    body = _planar_gz(np.full(n, lo), np.full(n, lo), np.full(n, hi))
    docs = detect_and_build(body, _man(n, codec="mag-i16-gz"),
                            sensor_id="EP0EA", monitor_id="BENCH-045")
    assert docs == []


def test_a_frozen_axis_is_rejected():
    """A stuck driver holds a plausible mid-scale value and passes a rail test."""
    X, Y, Z = _quiet()
    Y[:] = -40.0
    ok, reason = frame_usable(X, Y, Z, _man(len(X)))
    assert ok is False and reason.startswith("frozen")


def test_a_gapped_frame_is_rejected():
    """EJ0E0/EP0F9 miss drains: 30000 samples spanning 1700 s. Samples are not
    evenly spaced, so start_ms and duration_ms would be fiction."""
    X, Y, Z = _quiet(3000)
    m = _man(3000, duration_ms=1_700_000)     # actual ~1.8 Hz vs stated 50
    ok, reason = frame_usable(X, Y, Z, m)
    assert ok is False and reason.startswith("gapped")


def test_a_large_offset_is_NOT_a_fault():
    """EP0E5 (69.9 uT) and GW0DD (87.2 uT) sit above Earth's range from hard-iron
    distortion and are working sensors. They must keep detecting."""
    rng = np.random.default_rng(3)
    n = 1500
    X = np.full(n, 62.0) + rng.normal(0, 0.25, n)
    Y = np.full(n, -55.0) + rng.normal(0, 0.25, n)
    Z = np.full(n, 30.0) + rng.normal(0, 0.25, n)
    assert frame_usable(X, Y, Z, _man(n))[0] is True
    X[700:760] += 9.0
    assert find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0) != []


# --- detection -----------------------------------------------------------------

def test_a_quiet_field_produces_no_events():
    assert find_events(*_quiet(), captured_ms=T0, rate_hz=RATE, baseline_s=4.0) == []


def test_one_pass_is_one_event_with_the_five_fields():
    X, Y, Z = _quiet()
    X[700:760] += 9.0                              # 60 samples = 1.2 s
    ev = find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0)
    assert len(ev) == 1
    e = ev[0]
    assert abs(e["start_ms"] - (T0 + 700 * 20)) < 200      # time
    assert 900 < e["duration_ms"] < 1600                    # duration
    assert e["peak_ut"] > 8.0                               # peak
    assert 0.0 <= e["azimuth_deg"] < 360.0                  # azimuth
    assert e["ambiguous"] is True


def test_two_separated_passes_are_two_events():
    X, Y, Z = _quiet()
    X[300:360] += 9.0
    X[900:960] += 9.0
    assert len(find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0)) == 2


def test_a_single_sample_spike_is_below_the_minimum_duration():
    X, Y, Z = _quiet()
    X[700] += 40.0
    assert find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0,
                       min_event_ms=MIN_EVENT_MS) == []


def test_azimuth_is_measured_from_the_fields_own_north():
    """Nothing reports a device heading, so north is the baseline field's own
    horizontal direction: a residual ALONG it reads ~0 deg, across it ~90/270."""
    n, rng = 1500, np.random.default_rng(11)
    X = np.full(n, 20.0) + rng.normal(0, 0.2, n)     # baseline along +X = 'north'
    Y = np.full(n, 0.0) + rng.normal(0, 0.2, n)
    Z = np.full(n, 30.0) + rng.normal(0, 0.2, n)
    along = X.copy(); along[700:760] += 9.0
    e = find_events(along, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0)[0]
    assert min(e["azimuth_deg"], 360 - e["azimuth_deg"]) < 10.0

    across = Y.copy(); across[700:760] += 9.0
    e2 = find_events(X, across, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0)[0]
    assert abs(e2["azimuth_deg"] - 90) < 10 or abs(e2["azimuth_deg"] - 270) < 10


def test_the_opposite_end_is_always_carried():
    """A dipole gives an axis, not a direction — committing to one end would be a
    coin flip presented as a fact."""
    X, Y, Z = _quiet()
    X[700:760] += 9.0
    e = find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0)[0]
    assert abs(((e["azimuth_deg"] + 180) % 360) - e["azimuth_alt_deg"]) < 0.2


def test_an_event_touching_a_frame_edge_is_flagged():
    """Frames are contiguous, so a real pass can straddle a boundary. It is marked
    rather than stitched — ingest replicas share no memory.

    The event is kept well under half the baseline window on purpose: past that
    the rolling median follows the excursion and the residual collapses. See the
    limit documented on find_events."""
    X, Y, Z = _quiet()
    X[-40:] += 9.0                                 # 40 of a 201-sample window
    e = find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0)[0]
    assert e["truncated_end"] is True and e["truncated_start"] is False


def test_an_excursion_longer_than_half_the_baseline_is_absorbed():
    """Pins the documented limit so a future tuner sees it as intent, not a bug."""
    X, Y, Z = _quiet()
    X[600:900] += 9.0                              # 300 samples vs a 201 window
    assert find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0) == []
    # ...and is found once the baseline is wide enough to still call it a transient
    assert find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=20.0) != []


def test_a_higher_threshold_suppresses_a_weak_pass():
    X, Y, Z = _quiet()
    X[700:760] += 2.0
    assert find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0,
                       threshold_ut=NOISE_FLOOR_UT) != []
    assert find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0,
                       threshold_ut=6.0) == []


# --- docs ----------------------------------------------------------------------

def test_doc_id_is_idempotent_so_a_replayed_frame_upserts():
    X, Y, Z = _quiet()
    X[700:760] += 9.0
    ev = find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0)
    a = build_docs(ev, sensor_id="EJ0B8", monitor_id="BENCH-020")
    b = build_docs(ev, sensor_id="EJ0B8", monitor_id="BENCH-020")
    assert a[0]["id"] == b[0]["id"] == f"EJ0B8:{ev[0]['start_ms']}"


def test_doc_carries_identity_and_labels_north_as_magnetic():
    X, Y, Z = _quiet()
    X[700:760] += 9.0
    ev = find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0)
    d = build_docs(ev, sensor_id="EJ0B8", monitor_id="BENCH-020",
                   site_norm="Jordan", org="Jackalope")[0]
    assert d["device_id"] == "EJ0B8"          # partition key = the SENSOR
    assert d["monitor_id"] == "BENCH-020"     # provenance: the reporting Gauger
    assert d["site_norm"] == "Jordan" and d["org"] == "Jackalope"
    assert d["north"] == "magnetic"           # no declination model; labelled raw
    assert set(d) >= {"start_ms", "duration_ms", "peak_ut", "azimuth_deg"}


def test_detect_and_build_never_raises_on_a_corrupt_body():
    assert detect_and_build(b"not a frame", _man(100),
                            sensor_id="EJ0B8", monitor_id="BENCH-020") == []


def test_end_to_end_from_an_encoded_frame():
    """Uses a SMOOTH pass, because this path runs the continuity gate and a
    rectangular step is the artifact signature, not a pass (see `_pass`)."""
    X, Y, Z = _quiet()
    _pass(X, 700)
    body = _planar_flac_unknown_len(X, Y, Z)
    docs = detect_and_build(body, _man(len(X)), sensor_id="EJ0B8",
                            monitor_id="BENCH-020", site_norm="Jordan", org="Jackalope")
    assert len(docs) == 1
    assert docs[0]["peak_ut"] > 5.0 and docs[0]["azimuth_deg"] is not None


# --- the publish gate on peak ----------------------------------------------------

def test_min_peak_gate_is_off_by_default_in_find_events():
    """find_events is the DETECTOR; the gate is a publish decision. Leaving it off
    by default keeps the detector's own behaviour and every existing caller intact."""
    X, Y, Z = _quiet()
    _pass(X, 700, amp=2.0)
    assert find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0) != []


def test_min_peak_gate_drops_weak_events_and_keeps_strong_ones():
    X, Y, Z = _quiet()
    _pass(X, 300, amp=1.8)                      # weak  -> peak ~1.9
    _pass(X, 900, amp=9.0)                      # strong
    kw = dict(captured_ms=T0, rate_hz=RATE, baseline_s=4.0)
    assert len(find_events(X, Y, Z, **kw)) == 2
    kept = find_events(X, Y, Z, **kw, min_peak_ut=2.4)
    assert len(kept) == 1 and kept[0]["peak_ut"] > 2.4


def test_the_gate_does_not_shorten_the_events_it_keeps():
    """The whole point of gating on PEAK rather than raising the floor: a kept
    event still carries the duration/extent measured at the low threshold."""
    X, Y, Z = _quiet()
    _pass(X, 700, amp=9.0)
    kw = dict(captured_ms=T0, rate_hz=RATE, baseline_s=4.0)
    ungated = find_events(X, Y, Z, **kw)[0]
    gated = find_events(X, Y, Z, **kw, min_peak_ut=2.4)[0]
    assert gated["duration_ms"] == ungated["duration_ms"]
    assert gated["start_ms"] == ungated["start_ms"]


def test_raising_the_floor_would_have_lost_the_event_the_gate_keeps():
    """REGRESSION GUARD. Raising `threshold_ut` instead of using the peak gate
    collapses duration (it is time spent ABOVE the floor) until MIN_EVENT_MS drops
    the event. Measured on live data, floor=2.4 lost 3 of the 6 strongest events on
    record; the same 2.4 as a peak gate kept all of them. Do not 'simplify' this by
    raising the floor."""
    X, Y, Z = _quiet()
    _pass(X, 700, amp=2.0)                      # peak ~2.45, just over the gate
    kw = dict(captured_ms=T0, rate_hz=RATE)     # default 10 s baseline
    assert find_events(X, Y, Z, **kw, min_peak_ut=2.4) != []          # gate: kept
    assert find_events(X, Y, Z, **kw, threshold_ut=2.4) == []         # floor: lost


def test_detect_and_build_applies_the_gate_by_default():
    X, Y, Z = _quiet()
    _pass(X, 700, amp=1.8)                      # peak ~1.99, under MIN_PEAK_UT
    body = _planar_flac_unknown_len(X, Y, Z)
    assert detect_and_build(body, _man(len(X)), sensor_id="EJ0B8",
                            monitor_id="BENCH-020") == []
    assert detect_and_build(body, _man(len(X)), sensor_id="EJ0B8",
                            monitor_id="BENCH-020", min_peak_ut=0.0) != []


# --- the splice gate + attribution ----------------------------------------------

def test_a_spliced_frame_is_rejected_despite_a_perfect_aggregate_rate():
    """BENCH-018/2026/08/17/01-3004: 3395 samples / 67880 ms = 50.00 Hz exactly,
    dropped_samples=0, so the `gapped` rate check passes at 0.00% disagreement —
    but |B| steps 29 uT on one axis in one 20 ms sample and HOLDS. That single
    frame produced 5 of the 7 largest events ever recorded."""
    X, Y, Z = _quiet(3000)
    Y[1500:] -= 29.0                       # a splice: step, then hold
    m = _man(3000)
    actual = (3000 - 1) * 1000.0 / m["duration_ms"]
    assert abs(actual - RATE) / RATE < 0.001          # the rate gate sees nothing
    ok, reason = frame_usable(X, Y, Z, m)
    assert ok is False and reason.startswith("spliced")


def test_a_smooth_pass_survives_the_continuity_gate():
    """The gate must not eat real events. EP0E5's confirmed 9.05 uT pass had a
    max per-sample |B| step of 0.55 uT — below its own healthy control frame."""
    X, Y, Z = _quiet()
    _pass(X, 700)
    assert frame_usable(X, Y, Z, _man(len(X)))[0] is True
    assert find_events(X, Y, Z, captured_ms=T0, rate_hz=RATE, baseline_s=4.0) != []


def test_a_hard_iron_offset_still_passes_the_continuity_gate():
    """EP0E5 (69.9 uT) / GW0DD (87.2 uT) have large OFFSETS but ordinary per-sample
    deltas. Continuity leaves them alone where an amplitude gate would kill them."""
    rng = np.random.default_rng(5)
    n = 1500
    X = np.full(n, 62.0) + rng.normal(0, 0.25, n)
    Y = np.full(n, -55.0) + rng.normal(0, 0.25, n)
    Z = np.full(n, 30.0) + rng.normal(0, 0.25, n)
    assert frame_usable(X, Y, Z, _man(n))[0] is True
    _pass(X, 700)
    assert frame_usable(X, Y, Z, _man(n))[0] is True


def test_an_unpaired_monitor_publishes_nothing():
    """A mag anomaly is always attributed to the SENSOR. `resolve_sensor` falls
    back to the monitor's own id when unpaired, so sensor_id == monitor_id means
    there is no sensor to attribute to and the honest output is no document."""
    X, Y, Z = _quiet()
    _pass(X, 700)
    body = _planar_flac_unknown_len(X, Y, Z)
    m = _man(len(X))
    assert detect_and_build(body, m, sensor_id="BENCH-082",
                            monitor_id="BENCH-082") == []
    # the same frame from a PAIRED monitor still publishes
    assert detect_and_build(body, m, sensor_id="EJ0B8", monitor_id="BENCH-020") != []
