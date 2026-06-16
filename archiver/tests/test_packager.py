"""HourBucket dedup invariant.

The reclaim can re-deliver a stream entry that is still pending in a not-yet-
flushed bucket; HourBucket.add must not concatenate it twice (that was the
duplication that inflated hourly blobs to ~2.5x). See packager.HourBucket.add
and main._reclaim.
"""
from archiver.packager import Burst, HourBucket


def _burst(seq):
    return Burst(device_id="dev", origin="prod", seq=seq, captured_ms=seq * 5000,
                 sample_rate=8000, site="S", flac=b"x")


def _bucket():
    return HourBucket(device_id="dev", origin="prod", hour_key="2026/06/16/11",
                      opened_monotonic=0.0)


def test_redelivered_stream_id_is_dropped():
    bkt = _bucket()
    bkt.add(_burst(1), msg_id=b"1-0")
    bkt.add(_burst(1), msg_id=b"1-0")   # reclaim re-delivers the same entry
    bkt.add(_burst(2), msg_id=b"2-0")
    assert [b.seq for b in bkt.bursts] == [1, 2]   # the duplicate was not concatenated
    assert bkt.msg_ids == [b"1-0", b"2-0"]         # and acked once each


def test_distinct_entries_all_kept():
    bkt = _bucket()
    for i in range(3):
        bkt.add(_burst(i), msg_id=f"{i}-0".encode())
    assert [b.seq for b in bkt.bursts] == [0, 1, 2]


def test_id_less_add_keeps_append_behavior():
    # No stream id to key on -> preserve prior append-everything behavior.
    bkt = _bucket()
    bkt.add(_burst(1))
    bkt.add(_burst(1))
    assert len(bkt.bursts) == 2
