"""Truncating a misbehaving producer's frames onto its own timestamp grid.

SH010 delivers 32768 samples (4.096s at 8kHz) but intermittently stamps frames
4.000s apart, so a pair claims the same 96ms, package() fails closed, and the
WHOLE bucket is lost. Trimming each frame to the grid (32000 samples) makes an
overlap arithmetically impossible -- no running state, no cascade, no special
case, at a fixed 2.34% cost on this device.
"""
from __future__ import annotations

import io

import numpy as np
import pytest
import soundfile as sf

from archiver.packager import Burst, HourBucket, SemanticBurstConflict, package

RATE = 8000
FRAME = 32768          # 4.096 s -- what SH010 actually delivers
GRID = 32000           # 4.000 s -- what its timestamps assume


def _burst(seq, captured_ms, device="SH010", samples=FRAME):
    pcm = np.random.default_rng(seq).integers(-2000, 2000, size=samples, dtype=np.int16)
    buf = io.BytesIO()
    sf.write(buf, pcm, RATE, format="FLAC", subtype="PCM_16")
    return Burst(device_id=device, origin="gov", seq=seq, captured_ms=captured_ms,
                 sample_rate=RATE, site="Shaw", flac=buf.getvalue(), codec="flac")


def _bucket(bursts, device="SH010"):
    b = HourBucket(device_id=device, origin="gov", hour_key="2026/08/09/05",
                   opened_monotonic=0.0, bucket_start=0)
    for x in bursts:
        b.add(x, None)
    return b


def _run(n, device="SH010"):
    t0 = 1786250466000
    return [_burst(i, t0 + 4000 * i, device=device) for i in range(n)]


def test_without_the_grid_the_bucket_is_lost(monkeypatch):
    monkeypatch.delenv("ARCHIVER_PRODUCER_FRAME_MS", raising=False)
    with pytest.raises(SemanticBurstConflict):
        package(_bucket(_run(2)))


def test_grid_trim_lets_a_long_run_archive(monkeypatch):
    """A 30-frame run archives with no accumulated state to get wrong."""
    monkeypatch.setenv("ARCHIVER_PRODUCER_FRAME_MS", "SH010:4000")
    _flac, manifest = package(_bucket(_run(30)))
    assert manifest["burst_count"] == 30, "every frame retained"
    assert manifest["total_samples"] == 30 * GRID, "each frame trimmed to the grid"


def test_the_loss_is_exactly_the_declared_cost(monkeypatch):
    """2.34% -- 768 of 32768 samples per frame. Pin it so it can't drift."""
    monkeypatch.setenv("ARCHIVER_PRODUCER_FRAME_MS", "SH010:4000")
    _flac, manifest = package(_bucket(_run(10)))
    kept, delivered = manifest["total_samples"], 10 * FRAME
    assert delivered - kept == 10 * 768
    assert abs((delivered - kept) / delivered - 0.0234) < 0.0005


def test_unlisted_device_is_untouched(monkeypatch):
    monkeypatch.setenv("ARCHIVER_PRODUCER_FRAME_MS", "SH010:4000")
    with pytest.raises(SemanticBurstConflict):
        package(_bucket(_run(2, device="SH013"), device="SH013"))


def test_never_pads_a_well_behaved_frame(monkeypatch):
    """A device already on-grid loses nothing, so a producer fix takes effect
    immediately without any config change here."""
    monkeypatch.setenv("ARCHIVER_PRODUCER_FRAME_MS", "SH010:4000")
    t0 = 1786250466000
    good = [_burst(0, t0, samples=GRID), _burst(1, t0 + 4000, samples=GRID)]
    _flac, manifest = package(_bucket(good))
    assert manifest["total_samples"] == 2 * GRID
