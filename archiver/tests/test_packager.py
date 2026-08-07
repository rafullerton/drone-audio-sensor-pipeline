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


# --- (captured_ms, seq) dedup on package() + merge_hourly() ---------------------
import io

import numpy as np
import soundfile as sf

from archiver.packager import merge_hourly, package

_SR = 8000


def _flac_burst(seq, captured_ms, val=1, nsamples=8000):
    buf = io.BytesIO()
    sf.write(buf, np.full(nsamples, val, dtype=np.int16), _SR, format="FLAC", subtype="PCM_16")
    return Burst(device_id="dev", origin="prod", seq=seq, captured_ms=captured_ms,
                 sample_rate=_SR, site="S", flac=buf.getvalue())


def _real_bucket(bursts):
    bkt = HourBucket(device_id="dev", origin="prod", hour_key="2026/06/16/11-0000",
                     opened_monotonic=0.0, sample_rate=_SR)
    for i, b in enumerate(bursts):
        bkt.add(b, msg_id=f"{i}-0".encode())   # distinct msg_ids -> all reach the bucket
    return bkt


def test_package_dedups_same_identity_under_different_msgids():
    # Same (captured_ms, seq) re-ingested as a NEW stream entry (backfill/re-drop).
    bkt = _real_bucket([_flac_burst(1, 5000), _flac_burst(1, 5000), _flac_burst(2, 10000)])
    _flac, man = package(bkt)
    assert man["burst_count"] == 2            # the duplicate identity dropped
    assert man["total_samples"] == 16000      # 2 * 8000, not 3


def test_merge_appends_only_new_bursts():
    f1, m1 = package(_real_bucket([_flac_burst(1, 5000, val=1), _flac_burst(2, 10000, val=2)]))
    f2, m2 = package(_real_bucket([_flac_burst(2, 10000, val=2), _flac_burst(3, 15000, val=3)]))
    _mf, mm = merge_hourly(f1, m1, f2, m2, _SR)
    assert mm["burst_count"] == 3                       # burst 2 overlap deduped
    assert mm["total_samples"] == 24000                 # 3 * 8000, not 4
    assert sorted(b["seq"] for b in mm["bursts"]) == [1, 2, 3]


def test_merge_identical_is_idempotent():
    f, m = package(_real_bucket([_flac_burst(1, 5000), _flac_burst(2, 10000)]))
    mf, mm = merge_hourly(f, m, f, m, _SR)
    assert mm["burst_count"] == 2                        # nothing new appended
    assert mm["total_samples"] == m["total_samples"]
    assert mf == f                                       # existing returned byte-for-byte
