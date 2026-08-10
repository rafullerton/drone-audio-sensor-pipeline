from __future__ import annotations

import pytest

from blob_finalizer.compaction import (
    SegmentCompactor,
    window_key,
    window_start_s,
)

HOUR = 3600
QUARTER = 900
# 2026-08-09 16:00:01 UTC
BASE_MS = 1_786_291_201_000


def rec(captured_ms, *, name="seg", device="EJ0CD", seq=1, sr=8000, site="Jordan"):
    return {
        "name": name, "flac": b"FLACDATA", "device_id": device, "origin": "prod",
        "seq": seq, "captured_ms": captured_ms, "sample_rate": sr, "site": site,
        "codec": "flac", "bypass_voice": True, "src_stream": "blob-finalizer",
    }


class FakeBlob:
    def __init__(self, records, *, delete_raises=False):
        self.records = records
        self.deleted: list[list[str]] = []
        self.recover_cutoffs: list[object] = []
        self._delete_raises = delete_raises

    def recover_outbox(self, modified_before=None):
        self.recover_cutoffs.append(modified_before)
        return iter(self.records)

    def delete_outbox(self, names, expected_sources_by_name=None):
        if self._delete_raises:
            raise RuntimeError("delete boom")
        self.deleted.append(list(names))


class FakePublisher:
    def __init__(self, *, raises=False):
        self.buckets = []
        self._raises = raises

    def publish_hour(self, bucket):
        if self._raises:
            raise RuntimeError("publish boom")
        self.buckets.append(bucket)
        return object()


def test_window_key_matches_archiver_shape():
    """Compacted objects must land on the same paths the per-burst path used."""
    assert window_key(BASE_MS, HOUR) == "2026/08/09/16"
    assert window_key(BASE_MS, QUARTER) == "2026/08/09/16-0000"
    # a capture 20 minutes later belongs to the second quarter, same hour
    assert window_key(BASE_MS + 20 * 60_000, QUARTER) == "2026/08/09/16-1500"
    assert window_key(BASE_MS + 20 * 60_000, HOUR) == "2026/08/09/16"


def test_window_start_is_aligned_not_relative():
    start = window_start_s(BASE_MS, QUARTER)
    assert start % QUARTER == 0
    assert start <= BASE_MS // 1000 < start + QUARTER


def test_many_segments_become_ONE_publish():
    """The whole point: N bursts -> 1 archive commit, not N."""
    records = [rec(BASE_MS + i * 4000, name=f"seg{i}", seq=i) for i in range(180)]
    blob, pub = FakeBlob(records), FakePublisher()
    c = SegmentCompactor(blob, pub, window_seconds=QUARTER, grace_seconds=0,
                         clock=lambda: BASE_MS / 1000 + 4000)

    results = c.compact_due()

    assert len(pub.buckets) == 1
    assert len(pub.buckets[0].bursts) == 180
    assert results[0].segments == 180 and results[0].published
    assert blob.deleted == [[f"seg{i}" for i in range(180)]]


def test_bursts_are_committed_in_capture_order():
    records = [rec(BASE_MS + 8000, name="c", seq=3),
               rec(BASE_MS, name="a", seq=1),
               rec(BASE_MS + 4000, name="b", seq=2)]
    blob, pub = FakeBlob(records), FakePublisher()
    SegmentCompactor(blob, pub, window_seconds=QUARTER, grace_seconds=0,
                     clock=lambda: BASE_MS / 1000 + 4000).compact_due()

    captured = [b.captured_ms for b in pub.buckets[0].bursts]
    assert captured == sorted(captured)


def test_separate_devices_and_windows_do_not_merge():
    records = [
        rec(BASE_MS, name="a", device="EJ0CD"),
        rec(BASE_MS, name="b", device="EP0E5"),
        rec(BASE_MS + 20 * 60_000, name="c", device="EJ0CD"),  # next quarter
    ]
    blob, pub = FakeBlob(records), FakePublisher()
    SegmentCompactor(blob, pub, window_seconds=QUARTER, grace_seconds=0,
                     clock=lambda: BASE_MS / 1000 + 4000).compact_due()

    assert len(pub.buckets) == 3
    keys = {(b.device_id, b.hour_key) for b in pub.buckets}
    assert keys == {("EJ0CD", "2026/08/09/16-0000"),
                    ("EP0E5", "2026/08/09/16-0000"),
                    ("EJ0CD", "2026/08/09/16-1500")}


def test_window_is_not_compacted_until_grace_has_passed():
    """A window boundary is not the end of arrivals -- SH010/EJ0B8 proved that."""
    records = [rec(BASE_MS, name="a")]
    blob, pub = FakeBlob(records), FakePublisher()
    end = window_start_s(BASE_MS, QUARTER) + QUARTER
    c = SegmentCompactor(blob, pub, window_seconds=QUARTER, grace_seconds=300,
                         clock=lambda: end + 299)          # one second short

    assert c.compact_due() == []
    assert pub.buckets == []
    assert blob.deleted == []

    c._clock = lambda: end + 301
    assert len(c.compact_due()) == 1


def test_segments_are_retained_when_publish_fails():
    """Compact-then-delete: a failed publish must never lose the audio."""
    records = [rec(BASE_MS, name="a")]
    blob, pub = FakeBlob(records), FakePublisher(raises=True)
    c = SegmentCompactor(blob, pub, window_seconds=QUARTER, grace_seconds=0,
                         clock=lambda: BASE_MS / 1000 + 4000)

    results = c.compact_due()

    assert results[0].published is False
    assert "publish boom" in results[0].error
    assert blob.deleted == []          # the audio is still recoverable


def test_delete_failure_is_reported_but_not_fatal():
    records = [rec(BASE_MS, name="a")]
    blob, pub = FakeBlob(records, delete_raises=True), FakePublisher()
    c = SegmentCompactor(blob, pub, window_seconds=QUARTER, grace_seconds=0,
                         clock=lambda: BASE_MS / 1000 + 4000)

    results = c.compact_due()

    assert results[0].published is True     # audio is committed
    assert results[0].deleted is False
    assert "delete failed" in results[0].error


def test_one_bad_window_does_not_stop_the_pass():
    class Flaky(FakePublisher):
        def publish_hour(self, bucket):
            if bucket.device_id == "BAD":
                raise RuntimeError("nope")
            self.buckets.append(bucket)
            return object()

    records = [rec(BASE_MS, name="a", device="BAD"),
               rec(BASE_MS, name="b", device="GOOD")]
    blob, pub = FakeBlob(records), Flaky()
    results = SegmentCompactor(blob, pub, window_seconds=QUARTER, grace_seconds=0,
                               clock=lambda: BASE_MS / 1000 + 4000).compact_due()

    assert {r.device_id: r.published for r in results} == {"BAD": False, "GOOD": True}
    assert [b.device_id for b in pub.buckets] == ["GOOD"]


def test_unattributable_segments_are_skipped_not_published():
    """No capture time or device: leave it durable rather than guess a window."""
    records = [dict(rec(BASE_MS, name="ok")),
               dict(rec(0, name="no_time"), captured_ms=0),
               dict(rec(BASE_MS, name="no_dev"), device_id="")]
    blob, pub = FakeBlob(records), FakePublisher()
    results = SegmentCompactor(blob, pub, window_seconds=QUARTER, grace_seconds=0,
                               clock=lambda: BASE_MS / 1000 + 4000).compact_due()

    assert len(pub.buckets) == 1
    assert sum(r.segments for r in results) == 1
    assert blob.deleted == [["ok"]]


def test_recover_skips_in_flight_segments_via_cutoff():
    """Segments newer than the grace horizon are never downloaded."""
    blob, pub = FakeBlob([]), FakePublisher()
    now = BASE_MS / 1000 + 10_000
    SegmentCompactor(blob, pub, window_seconds=QUARTER, grace_seconds=300,
                     clock=lambda: now).compact_due()

    cutoff = blob.recover_cutoffs[0]
    assert cutoff is not None
    assert abs(cutoff.timestamp() - (now - 300)) < 1


def test_pass_is_capped_so_one_run_cannot_run_away():
    records = [rec(BASE_MS, name=f"s{i}", device=f"DEV{i}") for i in range(10)]
    blob, pub = FakeBlob(records), FakePublisher()
    results = SegmentCompactor(blob, pub, window_seconds=QUARTER, grace_seconds=0,
                               max_windows_per_pass=3,
                               clock=lambda: BASE_MS / 1000 + 4000).compact_due()

    assert len(results) == 3
    assert len(pub.buckets) == 3


@pytest.mark.parametrize("bad", [0, -1])
def test_invalid_configuration_is_rejected(bad):
    with pytest.raises(ValueError):
        SegmentCompactor(FakeBlob([]), FakePublisher(), window_seconds=bad)
