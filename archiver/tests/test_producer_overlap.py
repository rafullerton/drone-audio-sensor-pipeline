"""Absorbing a KNOWN producer mis-stamp without discarding audio.

Shaw sensors capture 4.096s frames (32768 samples @ 8kHz) and the fleet normally
stamps them 4.096s apart, so consecutive frames abut exactly. SH010 intermittently
stamps a burst 4.000s after its predecessor while still carrying 4.096s of audio.
That 96ms overlap makes package() fail closed, and the whole bucket -- not just
the offending burst -- never archives.

Measured on 400 consecutive quarantined pairs: ZERO had byte-identical overlap
regions, and correlation stayed near zero even on the loudest. The overlap is
UNIQUE audio, so trimming it would destroy data. The declared start is what is
wrong, so the fix moves the start and keeps every sample.

These pin the three properties that make that safe:
  * opt-in per device -- an unlisted device still fails closed
  * bounded -- an overlap larger than the configured tolerance still fails closed
  * lossless -- every input sample survives into the packaged audio
"""
from __future__ import annotations

import numpy as np
import pytest

from archiver.packager import (
    Burst,
    HourBucket,
    SemanticBurstConflict,
    package,
)

RATE = 8000
FRAME = 32768                      # 4.096 s at 8 kHz -- the real Shaw frame


def _burst(seq: int, captured_ms: int, *, device: str = "SH010") -> Burst:
    # Distinct audio per burst so a dropped burst is detectable in the output.
    rng = np.random.default_rng(seq)
    pcm = rng.integers(-2000, 2000, size=FRAME, dtype=np.int16)
    import io

    import soundfile as sf
    buf = io.BytesIO()
    sf.write(buf, pcm, RATE, format="FLAC", subtype="PCM_16")
    return Burst(
        device_id=device, origin="gov", seq=seq, captured_ms=captured_ms,
        sample_rate=RATE, site="Shaw", flac=buf.getvalue(), codec="flac",
    )


def _bucket(bursts, device="SH010") -> HourBucket:
    b = HourBucket(device_id=device, origin="gov", hour_key="2026/08/09/05",
                   opened_monotonic=0.0, bucket_start=0)
    for x in bursts:
        b.add(x, None)
    return b


def _mis_stamped_pair(device="SH010"):
    """Two frames stamped 4.000s apart while each carries 4.096s of audio."""
    t0 = 1786250466000
    return [_burst(0, t0, device=device), _burst(1, t0 + 4000, device=device)]


def test_unlisted_device_still_fails_closed(monkeypatch):
    """The default is unchanged: no device absorbs overlaps unless named."""
    monkeypatch.delenv("ARCHIVER_PRODUCER_OVERLAP_DEVICES", raising=False)
    with pytest.raises(SemanticBurstConflict):
        package(_bucket(_mis_stamped_pair()))


def test_listed_device_absorbs_the_96ms_mis_stamp(monkeypatch):
    monkeypatch.setenv("ARCHIVER_PRODUCER_OVERLAP_DEVICES", "SH010")
    flac, manifest = package(_bucket(_mis_stamped_pair()))
    assert flac, "a bucket that previously could not archive at all now publishes"
    assert manifest["burst_count"] == 2, "both bursts retained, neither dropped"


def test_no_audio_is_discarded(monkeypatch):
    """The whole point: re-stamping must keep every sample.

    --skip-overlap drops the conflicting burst and loses ~4s of unique audio per
    occurrence. Re-stamping keeps both frames end to end.
    """
    monkeypatch.setenv("ARCHIVER_PRODUCER_OVERLAP_DEVICES", "SH010")
    _flac, manifest = package(_bucket(_mis_stamped_pair()))
    assert manifest["total_samples"] == 2 * FRAME, (
        "expected both 4.096s frames intact; a trim or drop would show here")


def test_overlap_beyond_tolerance_still_fails_closed(monkeypatch):
    """A 2-second overlap is not this defect and must not be silently absorbed."""
    monkeypatch.setenv("ARCHIVER_PRODUCER_OVERLAP_DEVICES", "SH010")
    monkeypatch.setenv("ARCHIVER_PRODUCER_OVERLAP_MAX_MS", "128")
    t0 = 1786250466000
    pair = [_burst(0, t0), _burst(1, t0 + 2000)]      # 2.096s overlap
    with pytest.raises(SemanticBurstConflict):
        package(_bucket(pair))


def test_a_sibling_device_is_unaffected(monkeypatch):
    """Listing SH010 must not change behaviour for its Shaw siblings."""
    monkeypatch.setenv("ARCHIVER_PRODUCER_OVERLAP_DEVICES", "SH010")
    with pytest.raises(SemanticBurstConflict):
        package(_bucket(_mis_stamped_pair(device="SH013"), device="SH013"))


def test_correctly_stamped_frames_are_untouched(monkeypatch):
    """The fleet-normal 4.096s cadence must pass through unchanged."""
    monkeypatch.setenv("ARCHIVER_PRODUCER_OVERLAP_DEVICES", "SH010")
    t0 = 1786250466000
    good = [_burst(0, t0), _burst(1, t0 + 4096)]      # abuts exactly
    _flac, manifest = package(_bucket(good))
    assert manifest["burst_count"] == 2
    assert manifest["total_samples"] == 2 * FRAME


def test_a_long_run_of_mis_stamps_is_fully_absorbed(monkeypatch):
    """Mis-stamps arrive in RUNS, and each correction moves the timeline forward.

    Capping the CUMULATIVE shift abandons the run after one or two frames and the
    bucket fails anyway -- observed in production as "10 burst(s) re-stamped"
    immediately followed by a range-overlap conflict on the same window. The
    tolerance must bound the PER-FRAME discrepancy instead.
    """
    monkeypatch.setenv("ARCHIVER_PRODUCER_OVERLAP_DEVICES", "SH010")
    monkeypatch.setenv("ARCHIVER_PRODUCER_OVERLAP_MAX_MS", "128")
    t0 = 1786250466000
    # 30 consecutive frames, every one stamped 4.000s apart while carrying 4.096s.
    # By frame 2 the cumulative offset already exceeds the 128ms cap.
    run = [_burst(i, t0 + 4000 * i) for i in range(30)]
    _flac, manifest = package(_bucket(run))
    assert manifest["burst_count"] == 30, "every frame in the run must survive"
    assert manifest["total_samples"] == 30 * FRAME, "no audio discarded across the run"
