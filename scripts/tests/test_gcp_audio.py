"""Stitch / gap-fill invariants for the direct-GCP Shaw reader.

``_stitch`` must reproduce QST's /api/v1/audio _stream_audio placement exactly:
clips land at their wall-clock offset, gaps are zero-filled, overlaps are
first-clip-wins, and the result is always exactly the window length. These are
the correctness core of the backfill (it OVERWRITES archived blobs), so they
are worth pinning. ``_object_keys`` must mirror the provider's GCS candidate
ordering. No GCP access — pure functions only.
"""
import os
import sys
from datetime import datetime, timezone

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from gcp_audio import _object_keys, _stitch  # noqa: E402

SR = 100  # 1 s = 100 samples, keeps the arithmetic readable
W0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def _clip(offset_s, n, value):
    return (W0 + _delta(offset_s), np.full(n, value, dtype=np.int16))


def _delta(seconds):
    from datetime import timedelta
    return timedelta(seconds=seconds)


def test_gap_is_zero_filled_and_clips_are_placed_by_offset():
    # clip A [0..2s), clip B [5..6s) in a 10 s window -> silence in 2..5s and 6..10s.
    out = _stitch([_clip(0, 200, 1), _clip(5, 100, 2)], W0, SR, 1000)
    assert len(out) == 1000
    assert np.all(out[0:200] == 1)
    assert np.all(out[200:500] == 0)
    assert np.all(out[500:600] == 2)
    assert np.all(out[600:1000] == 0)


def test_overlap_is_first_clip_wins():
    # A [0..3s) then B starting at 2s -> B's first 1 s is already covered, dropped.
    out = _stitch([_clip(0, 300, 1), _clip(2, 300, 2)], W0, SR, 1000)
    assert np.all(out[0:300] == 1)        # A kept whole
    assert np.all(out[300:500] == 2)      # only B's tail past the cursor
    assert np.all(out[500:] == 0)


def test_clip_past_window_end_is_clipped():
    out = _stitch([_clip(4, 300, 3)], W0, SR, 500)  # starts at 4s, window is 5s
    assert len(out) == 500
    assert np.all(out[0:400] == 0)
    assert np.all(out[400:500] == 3)      # only the in-window 1 s survives


def test_clip_before_window_start_has_head_dropped():
    out = _stitch([_clip(-2, 300, 4)], W0, SR, 1000)  # starts 2s before W0
    assert np.all(out[0:100] == 4)        # only the part inside the window
    assert np.all(out[100:] == 0)


def test_fully_covered_later_clip_is_skipped():
    out = _stitch([_clip(0, 400, 1), _clip(1, 100, 2)], W0, SR, 1000)
    assert np.all(out[0:400] == 1)        # B sits entirely inside A -> ignored
    assert 2 not in out


def test_empty_clips_yield_all_silence_of_window_length():
    out = _stitch([], W0, SR, 320)
    assert len(out) == 320 and np.all(out == 0)


def test_object_keys_nested_hour_directory():
    keys = _object_keys(
        "ensco/SH/SH002/2026/03/24/14", "SH.SH002.Scell.20260324_140122.wav"
    )
    assert keys == [
        "ensco/SH/SH002/2026/03/24/14/SH.SH002.Scell.20260324_140122/SH.SH002.Scell.20260324_140122.wav",
        "ensco/SH/SH002/2026/03/24/14/SH.SH002.Scell.20260324_140122.wav",
    ]


def test_object_keys_path_already_has_stem():
    base = "ensco/SH/SH002/2026/03/24/14/SH.SH002.Scell.20260324_140122"
    keys = _object_keys(base, "SH.SH002.Scell.20260324_140122.wav")
    assert keys == [f"{base}/SH.SH002.Scell.20260324_140122.wav"]


def test_object_keys_path_already_has_filename_emits_no_bogus_flat():
    full = "ensco/SH/SH002/2026/03/24/14/SH.SH002.Scell.20260324_140122.wav"
    keys = _object_keys(full, "SH.SH002.Scell.20260324_140122.wav")
    assert keys == [full]  # no `.wav/.wav` fallback
