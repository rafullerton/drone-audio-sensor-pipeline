"""pop_due must enforce max_open_seconds as a backstop.

A burst whose captured_ms is in the FUTURE (station clock ahead) has a bucket_start
in the future, so the window-due test (`now >= bucket_start + window + grace`) never
fires — without the max_open backstop the bucket (and its audio) pins RAM forever and
is lost on restart. See batcher.Batcher.pop_due.
"""
import time
import types

from archiver.batcher import Batcher
from archiver.packager import Burst


def _cfg(window, grace, max_open):
    return types.SimpleNamespace(batch=types.SimpleNamespace(
        window_seconds=window, suppression_seconds=grace, max_open_seconds=max_open))


def _burst(captured_ms):
    return Burst(device_id="DEV", origin="prod", seq=1, captured_ms=captured_ms,
                 sample_rate=8000, site="S", flac=b"x")


def test_future_dated_bucket_is_not_window_due():
    now = time.time()
    b = Batcher(_cfg(900, 60, 10_000_000))         # backstop far away
    b.add(_burst(int((now + 7200) * 1000)))        # +2h clock skew
    assert b.pop_due(now) == []                    # window never due, backstop not hit


def test_max_open_backstop_flushes_stuck_bucket():
    now = time.time()
    b = Batcher(_cfg(900, 60, 100))                # 100s backstop
    b.add(_burst(int((now + 7200) * 1000)))
    for k in b._buckets:                           # age it past max_open on the monotonic clock
        b._buckets[k].opened_monotonic = time.monotonic() - 200
    assert len(b.pop_due(now)) == 1                # backstop flushes it


def test_normal_window_due_still_flushes():
    now = time.time()
    b = Batcher(_cfg(900, 60, 10_000_000))
    b.add(_burst(int((now - 2000) * 1000)))        # window elapsed
    assert len(b.pop_due(now)) == 1
