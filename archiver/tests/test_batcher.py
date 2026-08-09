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


def _cfg(window, grace, max_open, *, pre_cutover=0, cutover_ms=0):
    return types.SimpleNamespace(batch=types.SimpleNamespace(
        window_seconds=window,
        pre_cutover_window_seconds=pre_cutover,
        partition_cutover_ms=cutover_ms,
        suppression_seconds=grace,
        max_open_seconds=max_open,
    ))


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


def test_origin_and_sample_rate_are_separate_archive_buckets():
    now_ms = int(time.time() * 1000)
    batcher = Batcher(_cfg(3600, 60, 10_000_000))
    prod_8k = _burst(now_ms)
    sim_8k = _burst(now_ms)
    sim_8k.origin = "sim"
    prod_16k = _burst(now_ms)
    prod_16k.sample_rate = 16_000

    batcher.add(prod_8k)
    batcher.add(sim_8k)
    batcher.add(prod_16k)

    buckets = batcher.pop_all()
    assert len(buckets) == 3
    assert {(bucket.origin, bucket.sample_rate) for bucket in buckets} == {
        ("prod", 8_000), ("sim", 8_000), ("prod", 16_000),
    }


def test_late_pre_cutover_owa_routes_to_legacy_hourly_key():
    cutover_ms = 1_786_096_800_000  # 2026-08-07T10:00:00Z
    batcher = Batcher(_cfg(
        900,
        60,
        10_000_000,
        pre_cutover=3600,
        cutover_ms=cutover_ms,
    ))

    # This burst can arrive days late; routing is based on trusted capture time,
    # never wall-clock arrival time or the currently configured live window.
    batcher.add(_burst(cutover_ms - 13 * 60_000))
    (bucket,) = batcher.pop_all()

    assert bucket.hour_key == "2026/08/07/09"


def test_post_cutover_owa_keeps_15_minute_layout_at_boundary():
    cutover_ms = 1_786_096_800_000  # 2026-08-07T10:00:00Z
    batcher = Batcher(_cfg(
        900,
        60,
        10_000_000,
        pre_cutover=3600,
        cutover_ms=cutover_ms,
    ))

    batcher.add(_burst(cutover_ms))
    batcher.add(_burst(cutover_ms + 16 * 60_000))
    buckets = sorted(batcher.pop_all(), key=lambda bucket: bucket.hour_key)

    assert [bucket.hour_key for bucket in buckets] == [
        "2026/08/07/10-0000",
        "2026/08/07/10-1500",
    ]


def test_shared_marker_window_overrides_stream_proposal_before_bucketing():
    cutover_ms = 1_786_096_800_000
    batcher = Batcher(_cfg(
        900,
        60,
        10_000_000,
        pre_cutover=3600,
        cutover_ms=cutover_ms,
    ))

    batcher.add(
        _burst(cutover_ms + 20 * 60_000),
        window_seconds=3600,
    )
    (bucket,) = batcher.pop_all()

    assert bucket.hour_key == "2026/08/07/10"
