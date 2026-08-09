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


# --- decoded interval/PCM reconciliation in package() + merge_hourly() ----------
import hashlib
import io

import numpy as np
import pytest
import soundfile as sf

import archiver.packager as packager_module
from archiver.packager import (
    DecodedPcmLimitExceeded,
    SemanticBurstConflict,
    SemanticBurstIdentityError,
    manifest_includes,
    merge_hourly,
    package,
    pcm_sha256,
)

_SR = 8000
_BASE_PUBLIC_BURST_FIELDS = {"seq", "captured_ms", "samples", "flac_bytes"}
def _assert_canonical_manifest(manifest):
    assert "source_id" not in manifest
    assert "source_ids" not in manifest
    assert "sources" not in manifest
    for entry in manifest["bursts"]:
        assert set(entry) == _BASE_PUBLIC_BURST_FIELDS


def _flac_burst(seq, captured_ms, val=1, nsamples=8000):
    buf = io.BytesIO()
    samples = np.full(nsamples, val, dtype=np.int16)
    sf.write(buf, samples, _SR, format="FLAC", subtype="PCM_16")
    return Burst(device_id="dev", origin="prod", seq=seq, captured_ms=captured_ms,
                 sample_rate=_SR, site="S", flac=buf.getvalue())


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _semantic_burst(
    seq, captured_ms, val, *, interval, source="recording-a", nsamples=_SR,
):
    samples = np.full(nsamples, val, dtype=np.int16)
    return _semantic_pcm_burst(
        seq, captured_ms, samples, interval=interval, source=source,
    )


def _semantic_pcm_burst(
    seq, captured_ms, samples, *, interval, source="recording-a",
):
    samples = np.asarray(samples, dtype=np.int16)
    buf = io.BytesIO()
    sf.write(buf, samples, _SR, format="FLAC", subtype="PCM_16")
    burst = Burst(
        device_id="dev", origin="prod", seq=seq, captured_ms=captured_ms,
        sample_rate=_SR, site="S", flac=buf.getvalue(),
    )
    burst.source_id = _hash(source)
    burst.interval_key = _hash(interval)
    burst.pcm_sha256 = pcm_sha256(samples)
    burst.burst_id = hashlib.sha256(
        f"{burst.interval_key}|{burst.pcm_sha256}".encode()
    ).hexdigest()
    return burst


def _real_bucket(bursts):
    bkt = HourBucket(device_id="dev", origin="prod", hour_key="2026/06/16/11-0000",
                     opened_monotonic=0.0, sample_rate=_SR)
    for i, b in enumerate(bursts):
        bkt.add(b, msg_id=f"{i}-0".encode())   # distinct msg_ids -> all reach the bucket
    return bkt


def _exact_semantic_burst(seq, captured_ms, pcm, *, epoch_start_sample,
                          sample_rate=44_100):
    pcm = np.asarray(pcm, dtype=np.int16)
    encoded = io.BytesIO()
    sf.write(encoded, pcm, sample_rate, format="FLAC", subtype="PCM_16")
    burst = Burst(
        device_id="dev", origin="prod", seq=seq, captured_ms=captured_ms,
        sample_rate=sample_rate, site="S", flac=encoded.getvalue(),
        epoch_start_sample=epoch_start_sample, timebase_hz=sample_rate,
    )
    burst.source_id = _hash(f"source-{seq}")
    burst.interval_key = _hash(
        f"dev/0/{captured_ms}/{sample_rate}/{len(pcm)}")
    burst.pcm_sha256 = pcm_sha256(pcm)
    burst.burst_id = hashlib.sha256(
        f"{burst.interval_key}|{burst.pcm_sha256}".encode()
    ).hexdigest()
    return burst


def _exact_bucket(bursts, sample_rate=44_100):
    bucket = HourBucket(
        device_id="dev", origin="prod", hour_key="1970/01/01/00-0000",
        opened_monotonic=0.0, sample_rate=sample_rate,
    )
    for i, burst in enumerate(bursts):
        bucket.add(burst, msg_id=f"exact-{i}".encode())
    return bucket


def test_decoded_pcm_limit_never_falls_through_to_ffmpeg(monkeypatch):
    class OversizedSoundFile:
        def __init__(self):
            self.reads = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, **_kwargs):
            self.reads += 1
            if self.reads == 1:
                return np.zeros(2, dtype=np.int16)
            return np.zeros(0, dtype=np.int16)

    fallback_calls = []

    def unexpected_fallback(*_args, **_kwargs):
        fallback_calls.append(True)
        return np.zeros(0, dtype=np.int16)

    monkeypatch.setattr(
        packager_module.sf, "SoundFile", lambda *_args, **_kwargs: OversizedSoundFile()
    )
    monkeypatch.setattr(
        packager_module, "_decode_with_ffmpeg", unexpected_fallback
    )

    with pytest.raises(DecodedPcmLimitExceeded, match="soundfile audio"):
        packager_module._decode(b"oversized", max_pcm_bytes=1)

    assert fallback_calls == []


def test_package_enforces_cumulative_decoded_pcm_limit():
    bucket = _real_bucket([
        _flac_burst(1, 5_000, val=1, nsamples=1_000),
        _flac_burst(2, 10_000, val=2, nsamples=1_000),
    ])

    with pytest.raises(DecodedPcmLimitExceeded, match="decoded PCM bytes"):
        package(bucket, max_pcm_bytes=3_000)


def test_exact_duplicate_merge_can_decode_two_inputs_at_partition_limit():
    flac, manifest = package(
        _real_bucket([_flac_burst(1, 5_000, nsamples=1_000)]),
        max_pcm_bytes=2_000,
    )

    merged_flac, merged_manifest = merge_hourly(
        flac,
        manifest,
        flac,
        manifest,
        _SR,
        max_pcm_bytes=2_000,
    )

    assert merged_flac == flac
    assert merged_manifest["total_samples"] == 1_000
    assert merged_manifest["burst_count"] == 1


def test_merge_rejects_union_over_pcm_limit_before_encoding(monkeypatch):
    existing_flac, existing_manifest = package(
        _real_bucket([_flac_burst(1, 5_000, val=1, nsamples=800)]),
        max_pcm_bytes=2_500,
    )
    incoming_flac, incoming_manifest = package(
        _real_bucket([_flac_burst(2, 10_000, val=2, nsamples=800)]),
        max_pcm_bytes=2_500,
    )
    writes = []

    def unexpected_write(*_args, **_kwargs):
        writes.append(True)
        raise AssertionError("oversized union reached the FLAC encoder")

    monkeypatch.setattr(packager_module.sf, "write", unexpected_write)

    with pytest.raises(DecodedPcmLimitExceeded, match="merged archive partition"):
        merge_hourly(
            existing_flac,
            existing_manifest,
            incoming_flac,
            incoming_manifest,
            _SR,
            max_pcm_bytes=2_500,
        )

    assert writes == []


def test_package_dedups_same_identity_under_different_msgids():
    # Same (captured_ms, seq) re-ingested as a NEW stream entry (backfill/re-drop).
    bkt = _real_bucket([_flac_burst(1, 5000), _flac_burst(1, 5000), _flac_burst(2, 10000)])
    _flac, man = package(bkt)
    assert man["burst_count"] == 2            # the duplicate identity dropped
    assert man["total_samples"] == 16000      # 2 * 8000, not 3
    _assert_canonical_manifest(man)


def test_merge_appends_only_new_bursts():
    f1, m1 = package(_real_bucket([_flac_burst(1, 5000, val=1), _flac_burst(2, 10000, val=2)]))
    f2, m2 = package(_real_bucket([_flac_burst(2, 10000, val=2), _flac_burst(3, 15000, val=3)]))
    _mf, mm = merge_hourly(f1, m1, f2, m2, _SR)
    assert mm["burst_count"] == 3                       # burst 2 overlap deduped
    assert mm["total_samples"] == 24000                 # 3 * 8000, not 4
    assert sorted(b["seq"] for b in mm["bursts"]) == [1, 2, 3]
    _assert_canonical_manifest(mm)


def test_merge_identical_is_idempotent():
    f, m = package(_real_bucket([_flac_burst(1, 5000), _flac_burst(2, 10000)]))
    mf, mm = merge_hourly(f, m, f, m, _SR)
    assert mm["burst_count"] == 2                        # nothing new appended
    assert mm["total_samples"] == m["total_samples"]
    assert mf == f                                       # existing returned byte-for-byte


def test_merge_rejects_sample_rate_change_without_mutating_existing_archive():
    existing_flac, existing_manifest = package(
        _real_bucket([_flac_burst(1, 5_000, val=1)])
    )
    incoming_rate = 16_000
    incoming_buf = io.BytesIO()
    sf.write(
        incoming_buf,
        np.full(incoming_rate, 2, dtype=np.int16),
        incoming_rate,
        format="FLAC",
        subtype="PCM_16",
    )
    incoming = Burst(
        device_id="dev", origin="prod", seq=2, captured_ms=6_000,
        sample_rate=incoming_rate, site="S", flac=incoming_buf.getvalue(),
    )
    incoming_bucket = HourBucket(
        device_id="dev", origin="prod", hour_key="2026/06/16/11-0000",
        opened_monotonic=0.0, sample_rate=incoming_rate,
    )
    incoming_bucket.add(incoming, msg_id=b"rate-change")
    incoming_flac, incoming_manifest = package(incoming_bucket)
    original_manifest = dict(existing_manifest)
    original_bursts = [dict(entry) for entry in existing_manifest["bursts"]]

    with pytest.raises(
        SemanticBurstIdentityError,
        match="sample-rate conflict: existing=8000, incoming=16000, bucket=16000",
    ):
        merge_hourly(
            existing_flac,
            existing_manifest,
            incoming_flac,
            incoming_manifest,
            incoming_rate,
        )

    assert existing_manifest == {**original_manifest, "bursts": original_bursts}
    with sf.SoundFile(io.BytesIO(existing_flac)) as committed:
        assert committed.samplerate == _SR
        assert committed.frames == _SR


def test_semantic_exact_retry_ignores_new_redis_and_sequence_identity():
    first = _semantic_burst(
        10, 50_000, 7, interval="dev/ch1/50000-51000",
    )
    retry = _semantic_burst(
        999, 50_000, 7, interval="dev/ch1/50000-51000",
        source="renamed-copy",
    )

    _flac, manifest = package(_real_bucket([first, retry]))

    assert manifest["burst_count"] == 1
    assert manifest["bursts"][0]["seq"] == first.seq
    _assert_canonical_manifest(manifest)


def test_operational_identity_does_not_collapse_nonoverlapping_intervals():
    original = _semantic_burst(
        1, 5_000, 8, interval="source-offset:0-8000",
    )
    shifted = _semantic_burst(
        2, 6_000, 8, interval="source-offset:0-8000",
    )

    _flac, manifest = package(_real_bucket([original, shifted]))

    assert manifest["burst_count"] == 2
    _assert_canonical_manifest(manifest)


def test_same_pcm_at_distinct_nonoverlapping_intervals_is_retained():
    first = _semantic_burst(1, 5_000, 8, interval="interval-1")
    second = _semantic_burst(2, 10_000, 8, interval="interval-2")

    _flac, manifest = package(_real_bucket([first, second]))

    assert manifest["burst_count"] == 2
    assert manifest["total_samples"] == 2 * _SR


def test_same_semantic_interval_with_different_pcm_is_conflict():
    first = _semantic_burst(
        1, 5_000, 9, interval="dev/ch1/5000-6000",
    )
    conflicting = _semantic_burst(
        2, 5_000, 10, interval="dev/ch1/5000-6000",
    )

    with pytest.raises(SemanticBurstConflict, match="aligned interval conflict"):
        package(_real_bucket([first, conflicting]))


def test_merge_rejects_conflicting_semantic_interval():
    first_flac, first_manifest = package(_real_bucket([_semantic_burst(
        1, 5_000, 9, interval="dev/ch1/5000-6000",
    )]))
    conflict_flac, conflict_manifest = package(_real_bucket([_semantic_burst(
        2, 5_000, 10, interval="dev/ch1/5000-6000",
    )]))

    with pytest.raises(SemanticBurstConflict, match="aligned interval conflict"):
        merge_hourly(
            first_flac, first_manifest, conflict_flac, conflict_manifest, _SR,
        )


def test_late_merge_rebuilds_audio_and_manifest_in_capture_order():
    later_flac, later_manifest = package(_real_bucket([
        _semantic_burst(2, 10_000, 2, interval="t:10000-11000"),
        _semantic_burst(3, 15_000, 3, interval="t:15000-16000"),
    ]))
    early_flac, early_manifest = package(_real_bucket([
        _semantic_burst(1, 5_000, 1, interval="t:5000-6000"),
    ]))

    merged_flac, merged_manifest = merge_hourly(
        later_flac, later_manifest, early_flac, early_manifest, _SR,
    )
    pcm, _ = sf.read(io.BytesIO(merged_flac), dtype="int16")

    assert [entry["captured_ms"] for entry in merged_manifest["bursts"]] == [
        5_000, 10_000, 15_000,
    ]
    assert [int(np.median(pcm[i * _SR:(i + 1) * _SR])) for i in range(3)] == [1, 2, 3]


def test_mixed_rollout_upgrades_aligned_legacy_without_duplicate_pcm():
    legacy_flac, legacy_manifest = package(_real_bucket([
        _flac_burst(1, 5_000, val=17),
    ]))
    semantic = _semantic_burst(
        99, 5_000, 17, interval="dev/ch1/5000-6000", source="backfill-copy",
    )
    retry_flac, retry_manifest = package(_real_bucket([semantic]))

    merged_flac, merged_manifest = merge_hourly(
        legacy_flac, legacy_manifest, retry_flac, retry_manifest, _SR,
    )

    assert merged_flac == legacy_flac
    assert merged_manifest["burst_count"] == 1
    assert merged_manifest["total_samples"] == _SR
    assert merged_manifest["bursts"][0]["seq"] == 1
    _assert_canonical_manifest(merged_manifest)


def test_mixed_rollout_aligned_different_pcm_is_conflict():
    legacy_flac, legacy_manifest = package(_real_bucket([
        _flac_burst(1, 5_000, val=17),
    ]))
    semantic_flac, semantic_manifest = package(_real_bucket([
        _semantic_burst(99, 5_000, 18, interval="dev/ch1/5000-6000"),
    ]))

    with pytest.raises(SemanticBurstConflict, match="aligned interval conflict"):
        merge_hourly(
            legacy_flac, legacy_manifest, semantic_flac, semantic_manifest, _SR,
        )


def test_merge_same_audio_from_another_source_does_not_publish_provenance():
    first = _semantic_burst(
        1, 5_000, 19, interval="dev/ch1/5000-6000", source="source-a",
    )
    retry = _semantic_burst(
        2, 5_000, 19, interval="dev/ch1/5000-6000", source="source-b",
    )
    first_flac, first_manifest = package(_real_bucket([first]))
    retry_flac, retry_manifest = package(_real_bucket([retry]))

    merged_flac, merged_manifest = merge_hourly(
        first_flac, first_manifest, retry_flac, retry_manifest, _SR,
    )

    assert merged_flac == first_flac
    assert merged_manifest["burst_count"] == 1
    assert merged_manifest["bursts"][0]["seq"] == first.seq
    _assert_canonical_manifest(merged_manifest)


def test_partially_overlapping_semantic_ranges_fail_closed():
    first_flac, first_manifest = package(_real_bucket([
        _semantic_burst(
            1, 5_000, 20, interval="five-second-window-a", nsamples=5 * _SR,
        ),
    ]))
    shifted_flac, shifted_manifest = package(_real_bucket([
        _semantic_burst(
            2, 7_000, 21, interval="five-second-window-b", nsamples=5 * _SR,
        ),
    ]))

    with pytest.raises(SemanticBurstConflict, match="range overlap conflict"):
        merge_hourly(
            first_flac, first_manifest, shifted_flac, shifted_manifest, _SR,
        )


def test_package_replaces_contained_prefix_with_matching_full_segment():
    full_pcm = (np.arange(5 * _SR, dtype=np.int32) % 30_000).astype(np.int16)
    prefix = _semantic_pcm_burst(
        1, 5_000, full_pcm[:2 * _SR], interval="partial-prefix",
        source="partial-source",
    )
    full = _semantic_pcm_burst(
        2, 5_000, full_pcm, interval="full-window", source="full-source",
    )

    encoded, manifest = package(_real_bucket([prefix, full]))
    decoded, _ = sf.read(io.BytesIO(encoded), dtype="int16")

    assert manifest["burst_count"] == 1
    assert manifest["total_samples"] == 5 * _SR
    assert manifest["bursts"][0]["seq"] == full.seq
    _assert_canonical_manifest(manifest)
    assert np.array_equal(decoded, full_pcm)


def test_package_rejects_contained_range_when_pcm_slice_differs():
    full_pcm = np.arange(5 * _SR, dtype=np.int16)
    mismatched = full_pcm[2 * _SR:3 * _SR].copy()
    mismatched[100] ^= 1
    full = _semantic_pcm_burst(
        1, 5_000, full_pcm, interval="full-window", source="full-source",
    )
    contained = _semantic_pcm_burst(
        2, 7_000, mismatched, interval="contained-window",
        source="partial-source",
    )

    with pytest.raises(SemanticBurstConflict, match="contained overlap conflict"):
        package(_real_bucket([full, contained]))


def test_merge_discards_matching_contained_tail_and_updates_provenance():
    full_pcm = (np.arange(5 * _SR, dtype=np.int32) % 30_000).astype(np.int16)
    full = _semantic_pcm_burst(
        1, 5_000, full_pcm, interval="full-window", source="full-source",
    )
    tail = _semantic_pcm_burst(
        2, 8_000, full_pcm[3 * _SR:], interval="partial-tail",
        source="tail-source",
    )
    full_flac, full_manifest = package(_real_bucket([full]))
    tail_flac, tail_manifest = package(_real_bucket([tail]))

    merged_flac, merged_manifest = merge_hourly(
        full_flac, full_manifest, tail_flac, tail_manifest, _SR,
    )

    assert merged_flac == full_flac
    assert merged_manifest["burst_count"] == 1
    assert merged_manifest["bursts"][0]["seq"] == full.seq
    _assert_canonical_manifest(merged_manifest)


def test_merge_rejects_contained_range_when_pcm_slice_differs():
    full_pcm = np.arange(5 * _SR, dtype=np.int16)
    mismatched = full_pcm[3 * _SR:].copy()
    mismatched[-1] ^= 1
    full = _semantic_pcm_burst(
        1, 5_000, full_pcm, interval="full-window", source="full-source",
    )
    tail = _semantic_pcm_burst(
        2, 8_000, mismatched, interval="partial-tail", source="tail-source",
    )
    full_flac, full_manifest = package(_real_bucket([full]))
    tail_flac, tail_manifest = package(_real_bucket([tail]))

    with pytest.raises(SemanticBurstConflict, match="contained overlap conflict"):
        merge_hourly(
            full_flac, full_manifest, tail_flac, tail_manifest, _SR,
        )


def test_merge_replaces_existing_partial_with_matching_full_segment():
    full_pcm = (np.arange(5 * _SR, dtype=np.int32) % 30_000).astype(np.int16)
    prefix = _semantic_pcm_burst(
        1, 5_000, full_pcm[:2 * _SR], interval="partial-prefix",
        source="partial-source",
    )
    full = _semantic_pcm_burst(
        2, 5_000, full_pcm, interval="full-window", source="full-source",
    )
    prefix_flac, prefix_manifest = package(_real_bucket([prefix]))
    full_flac, full_manifest = package(_real_bucket([full]))

    merged_flac, merged_manifest = merge_hourly(
        prefix_flac, prefix_manifest, full_flac, full_manifest, _SR,
    )
    decoded, _ = sf.read(io.BytesIO(merged_flac), dtype="int16")

    assert merged_manifest["burst_count"] == 1
    assert merged_manifest["bursts"][0]["seq"] == full.seq
    _assert_canonical_manifest(merged_manifest)
    assert np.array_equal(decoded, full_pcm)


def test_exact_44100_timeline_proves_shifted_partial_is_contained():
    # Millisecond-only arithmetic models these starts as 44.1 samples apart.
    # Receiver exact coordinates prove the actual deterministic offset is 44.
    sample_rate = 44_100
    grid_end = 5 * sample_rate
    outer_start = 44
    inner_start = 88
    outer_pcm = (np.arange(grid_end - outer_start, dtype=np.int32)
                 % 30_000).astype(np.int16)
    inner_pcm = outer_pcm[inner_start - outer_start:]
    outer = _exact_semantic_burst(
        1, 1, outer_pcm, epoch_start_sample=outer_start,
        sample_rate=sample_rate)
    inner = _exact_semantic_burst(
        2, 2, inner_pcm, epoch_start_sample=inner_start,
        sample_rate=sample_rate)

    encoded, manifest = package(_exact_bucket([inner, outer], sample_rate))
    decoded, decoded_rate = sf.read(io.BytesIO(encoded), dtype="int16")

    assert decoded_rate == sample_rate
    assert manifest["burst_count"] == 1
    assert np.array_equal(decoded, outer_pcm)
    _assert_canonical_manifest(manifest)


def test_canonical_boundary_fails_closed_without_fractional_sample_proof():
    sample_rate = 44_100
    grid_end = 5 * sample_rate
    outer_start = 44
    inner_start = 88
    outer_pcm = (np.arange(grid_end - outer_start, dtype=np.int32)
                 % 30_000).astype(np.int16)
    inner_pcm = outer_pcm[inner_start - outer_start:]
    outer = _exact_semantic_burst(
        1, 1, outer_pcm, epoch_start_sample=outer_start,
        sample_rate=sample_rate)
    inner = _exact_semantic_burst(
        2, 2, inner_pcm, epoch_start_sample=inner_start,
        sample_rate=sample_rate)
    inner_flac, inner_manifest = package(_exact_bucket([inner], sample_rate))
    outer_flac, outer_manifest = package(_exact_bucket([outer], sample_rate))

    _assert_canonical_manifest(outer_manifest)
    _assert_canonical_manifest(inner_manifest)
    # The canonical contract intentionally does not expose the operational
    # sample coordinates. Millisecond timestamps cannot prove this particular
    # fractional-sample containment after a commit, so merge must fail closed.
    with pytest.raises(SemanticBurstConflict, match="overlap conflict"):
        merge_hourly(
            inner_flac, inner_manifest, outer_flac, outer_manifest, sample_rate)


def test_source_id_is_opaque_but_semantic_contract_rejects_forged_ids():
    opaque = _semantic_burst(1, 5_000, 22, interval="interval")
    opaque.source_id = 'gov/inbound/blob.zip@"etag"'
    _flac, manifest = package(_real_bucket([opaque]))
    _assert_canonical_manifest(manifest)

    forged = _semantic_burst(2, 10_000, 23, interval="other-interval")
    forged.burst_id = "0" * 64
    with pytest.raises(SemanticBurstIdentityError, match="invalid burst_id"):
        package(_real_bucket([forged]))


def test_semantic_contract_accepts_uppercase_without_publishing_identity():
    burst = _semantic_burst(1, 5_000, 24, interval="interval")
    for field in ("source_id", "interval_key", "pcm_sha256", "burst_id"):
        setattr(burst, field, getattr(burst, field).upper())

    _flac, manifest = package(_real_bucket([burst]))

    _assert_canonical_manifest(manifest)


def test_opaque_source_without_semantic_identity_packages_as_legacy():
    burst = _flac_burst(1, 5_000, val=25)
    burst.source_id = 'govinboundmchmr/inbound/a.zip@"generation-7"'

    _flac, manifest = package(_real_bucket([burst]))

    assert manifest["burst_count"] == 1
    _assert_canonical_manifest(manifest)


def test_merge_scrubs_pre_cutover_provenance_from_manifest():
    first = _semantic_burst(1, 5_000, 26, interval="interval", source="source-a")
    retry = _semantic_burst(99, 5_000, 26, interval="interval", source="source-b")
    first_flac, first_manifest = package(_real_bucket([first]))
    retry_flac, retry_manifest = package(_real_bucket([retry]))
    first_manifest["source_ids"] = [first.source_id]
    first_manifest["bursts"][0].update({
        "source_id": first.source_id,
        "source_ids": [first.source_id],
        "interval_key": first.interval_key,
        "pcm_sha256": first.pcm_sha256,
        "burst_id": first.burst_id,
    })

    _merged_flac, merged_manifest = merge_hourly(
        first_flac, first_manifest, retry_flac, retry_manifest, _SR,
    )

    _assert_canonical_manifest(merged_manifest)


def test_manifest_includes_declines_without_persisted_content_proof():
    flac, manifest = package(_real_bucket([_flac_burst(1, 5_000, val=27)]))
    del flac

    assert manifest_includes(manifest, manifest) is False
