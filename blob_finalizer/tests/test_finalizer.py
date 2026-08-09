from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from archiver.blobstore import HourCommit
from blob_finalizer.admission import AdmissionResult, Disposition
from blob_finalizer.config import SourceConfig
from blob_finalizer.finalizer import BlobFinalizer, SourceClockInvalid
from blob_finalizer.ledger import (
    IncompleteSource,
    LedgerConflict,
    MemoryDocumentStore,
    SourceLedger,
    canonical_source_key,
)
from blob_finalizer.partition import ArchivePartitionConflict
from blob_finalizer.models import DownloadedSource, SourceRef
from blob_finalizer.runtime import FinalizerConfig, FinalizerMode
from blob_finalizer.source import DecodedPacket, GovMetadataResolver, InvalidAudioError


class Clock:
    def __init__(self, now_ms: int) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms


def _source(
    *, captured_ms, seconds=10, channels=1, sample_rate=10, soh=True,
    ring="quad",
):
    frames = seconds * sample_rate
    pcm = np.arange(frames * channels, dtype=np.int16).reshape(frames, channels)
    wav = io.BytesIO()
    sf.write(wav, pcm, sample_rate, format="WAV", subtype="PCM_16")
    if ring == "quad":
        group = "HI"
        location = {"latitude": 21.3, "longitude": -157.8, "altitude": 3}
    elif ring == "owa":
        group = "OTHER"
        location = {"latitude": 21.3, "longitude": -157.8, "altitude": 3}
    elif ring == "hold":
        group = "HI"
        location = {}
    else:
        raise ValueError(f"unsupported test ring: {ring}")
    metadata = {
        "device_id": "DEV",
        "group": group,
        "sample_rate": sample_rate,
        "captured_ms": captured_ms,
        "location": location,
    }
    if soh:
        metadata["soh"] = {"battery_percent": 90, "temperature_c": 25}
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("packet.json", json.dumps(metadata))
        archive.writestr("packet.wav", wav.getvalue())
    raw = payload.getvalue()
    return DownloadedSource(
        ref=SourceRef(
            account="gov", container="inbound", name="packet.zip", etag='"e1"'
        ),
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
        file=io.BytesIO(raw),
    )


class FakePublisher:
    def __init__(
        self, fail_hour="", partition_evidence=None, partition_winners=None
    ):
        self.calls = []
        self.fail_hour = fail_hour
        self.partition_evidence = partition_evidence or {}
        self.partition_winners = partition_winners or {}
        self.partition_lookups = []
        self.partition_resolutions = []
        self.buckets = []

    def partition_keys_for_hour(self, device_id, clock_hour_key, *, origin):
        self.partition_lookups.append((origin, device_id, clock_hour_key))
        return tuple(self.partition_evidence.get((device_id, clock_hour_key), ()))

    def resolve_partition_window(
        self, *, origin, device_id, clock_hour_key, proposed_window
    ):
        self.partition_resolutions.append(
            (origin, device_id, clock_hour_key, proposed_window)
        )
        return self.partition_winners.get(
            (origin, device_id, clock_hour_key), proposed_window
        )

    def publish_hour(self, bucket):
        self.buckets.append(bucket)
        self.calls.append((bucket.device_id, bucket.hour_key, len(bucket.bursts)))
        if bucket.hour_key == self.fail_hour:
            raise RuntimeError("injected hourly failure")
        audio_sha = hashlib.sha256(bucket.hour_key.encode()).hexdigest()
        manifest = {
            "_archive_commit": {
                "transaction_id": f"tx-{bucket.device_id}-{bucket.hour_key}",
                "audio_sha256": audio_sha,
            }
        }
        return HourCommit(
            flac=b"hour",
            manifest=manifest,
            blob_path=f"audio/revisions/{audio_sha}.flac",
            catalog_id_path=f"audio/prod/{bucket.device_id}/{bucket.hour_key}.flac",
        )

    def manifest_path_for(self, bucket):
        return f"audio/manifests/prod/{bucket.device_id}/{bucket.hour_key}.manifest.json"


class FakeSoh:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def write_soh_history(self, device_id, soh, *, strict=False):
        self.calls.append((device_id, soh, strict))
        if self.fail:
            raise RuntimeError("injected SOH failure")
        return f"{device_id}:{soh['captured_ms']}"


class Voice:
    def __init__(self, score=0.0):
        self.value = score
        self.calls = 0

    def score(self, _pcm, _sample_rate):
        self.calls += 1
        return SimpleNamespace(voice_score=self.value)


class SequenceVoice:
    def __init__(self, scores):
        self.scores = iter(scores)

    def score(self, _pcm, _sample_rate):
        return SimpleNamespace(voice_score=next(self.scores))


class FakeAdmission:
    def __init__(self, disposition=Disposition.PUBLISHED):
        self.events = []
        self.disposition = disposition
        self.counters = {}

    def admit(self, event):
        self.events.append(event)
        self.counters[self.disposition.value] = len(self.events)
        return AdmissionResult(
            event.event_id,
            self.disposition,
            event.stream,
            redis_id=f"{len(self.events)}-0",
        )


class FakeRecovery:
    def __init__(self):
        self.preserved = 0
        self.tiered = 0

    def preserve(self, source):
        self.preserved += 1
        return SimpleNamespace(
            container="raw-recovery",
            blob=f"sha256/{source.sha256}.zip",
            etag='"raw"',
            sha256=source.sha256,
            bytes_verified=source.size_bytes,
        )

    def tier_archive(self, proof, *, completion_allowed):
        assert completion_allowed()
        self.tiered += 1


def _build(
    clock,
    *,
    store=None,
    publisher=None,
    voice=None,
    admission=None,
    recovery=None,
    soh=None,
    mode=FinalizerMode.ACTIVE,
    tier_recovery_enabled=False,
    archive_hole_window_seconds=3600,
    archive_partition_cutover_ms=0,
    archive_post_cutover_window_seconds=0,
    archive_non_owa_hole_window_seconds=3600,
    max_archive_pcm_bytes=256 * 1024 * 1024,
    max_hour_working_set_bytes=512 * 1024 * 1024,
):
    ledger = SourceLedger(store or MemoryDocumentStore(), clock_ms=clock)
    cfg = FinalizerConfig(
        mode=mode,
        source_allowlist=("gov",) if mode is FinalizerMode.ACTIVE else (),
        worker_lease_ms=10_000_000,
        tier_recovery_enabled=tier_recovery_enabled,
        archive_hole_window_seconds=archive_hole_window_seconds,
        archive_partition_cutover_ms=archive_partition_cutover_ms,
        archive_post_cutover_window_seconds=archive_post_cutover_window_seconds,
        archive_non_owa_hole_window_seconds=(
            archive_non_owa_hole_window_seconds
        ),
    )
    source_cfg = SourceConfig(
        max_archive_pcm_bytes=max_archive_pcm_bytes,
        max_hour_working_set_bytes=max_hour_working_set_bytes
    )
    finalizer = BlobFinalizer(
        cfg,
        source_cfg,
        ledger=ledger,
        publisher=publisher or FakePublisher(),
        soh_store=soh or FakeSoh(),
        voice=voice or Voice(),
        admission=admission or FakeAdmission(),
        recovery=recovery or FakeRecovery(),
        resolver=GovMetadataResolver(),
        clock_ms=clock,
    )
    return finalizer, ledger


def _utc_ms(year, month, day, hour, minute=0, second=0):
    return int(datetime(
        year, month, day, hour, minute, second, tzinfo=timezone.utc
    ).timestamp() * 1000)


def test_enabled_finalizer_requires_explicit_pure_hole_layout():
    with pytest.raises(ValueError, match="explicit 900- or 3600-second"):
        FinalizerConfig(
            mode=FinalizerMode.ACTIVE,
            source_allowlist=("gov",),
        )

    with pytest.raises(ValueError, match="non-OWA archive hole window"):
        FinalizerConfig(
            mode=FinalizerMode.ACTIVE,
            source_allowlist=("gov",),
            archive_hole_window_seconds=3600,
        )


def test_partition_cutover_must_be_hour_aligned_and_define_post_layout():
    with pytest.raises(ValueError, match="align to a UTC hour"):
        FinalizerConfig(
            mode=FinalizerMode.ACTIVE,
            source_allowlist=("gov",),
            archive_hole_window_seconds=3600,
            archive_non_owa_hole_window_seconds=3600,
            archive_partition_cutover_ms=_utc_ms(2026, 8, 7, 10, 15),
            archive_post_cutover_window_seconds=900,
        )
    with pytest.raises(ValueError, match="post-cutover window"):
        FinalizerConfig(
            mode=FinalizerMode.ACTIVE,
            source_allowlist=("gov",),
            archive_hole_window_seconds=3600,
            archive_non_owa_hole_window_seconds=3600,
            archive_partition_cutover_ms=_utc_ms(2026, 8, 7, 10),
        )


def test_existing_hourly_catalog_key_overrides_15_minute_hole_policy():
    start = _utc_ms(2026, 8, 7, 5, 12)
    clock = Clock(start + 4 * 3_600_000)
    publisher = FakePublisher(partition_evidence={
        ("DEV", "2026/08/07/05"): ("2026/08/07/05",),
    })
    finalizer, _ = _build(
        clock,
        publisher=publisher,
        archive_hole_window_seconds=900,
    )

    finalizer.process(
        _source(captured_ms=start), owner="worker-1", source_alias="gov"
    )

    assert [call[1] for call in publisher.calls] == ["2026/08/07/05"]
    assert publisher.partition_lookups == [("gov", "DEV", "2026/08/07/05")]


def test_existing_15_minute_catalog_layout_routes_every_quarter_in_hour():
    start = _utc_ms(2026, 8, 7, 10, 14, 55)
    clock = Clock(start + 4 * 3_600_000)
    publisher = FakePublisher(partition_evidence={
        # One current quarter is enough to prove the clock hour uses the
        # 15-minute key family. The adjacent quarter is a catalog hole.
        ("DEV", "2026/08/07/10"): ("2026/08/07/10-0000",),
    })
    finalizer, _ = _build(
        clock,
        publisher=publisher,
        archive_hole_window_seconds=3600,
    )

    finalizer.process(
        _source(captured_ms=start), owner="worker-1", source_alias="gov"
    )

    assert [call[1] for call in publisher.calls] == [
        "2026/08/07/10-0000",
        "2026/08/07/10-1500",
    ]


def test_pure_hole_uses_explicit_hour_aligned_cutover_policy():
    start = _utc_ms(2026, 8, 7, 9, 59, 55)
    clock = Clock(start + 4 * 3_600_000)
    publisher = FakePublisher()
    finalizer, ledger = _build(
        clock,
        publisher=publisher,
        archive_hole_window_seconds=3600,
        archive_partition_cutover_ms=_utc_ms(2026, 8, 7, 10),
        archive_post_cutover_window_seconds=900,
    )

    result = finalizer.process(
        _source(captured_ms=start, ring="owa"),
        owner="worker-1",
        source_alias="gov",
    )

    assert [call[1] for call in publisher.calls] == [
        "2026/08/07/09",
        "2026/08/07/10-0000",
    ]
    persisted = ledger.require(result.source_key)["expected_hour_proofs"]
    assert [proof["hour_key"] for proof in persisted] == [
        "2026/08/07/09",
        "2026/08/07/10-0000",
    ]


@pytest.mark.parametrize("ring", ["quad", "hold"])
def test_post_cutover_non_owa_hole_keeps_explicit_hourly_layout(ring):
    start = _utc_ms(2026, 8, 7, 10, 20)
    clock = Clock(start + 4 * 3_600_000)
    publisher = FakePublisher()
    finalizer, _ = _build(
        clock,
        publisher=publisher,
        archive_hole_window_seconds=3600,
        archive_partition_cutover_ms=_utc_ms(2026, 8, 7, 10),
        archive_post_cutover_window_seconds=900,
        archive_non_owa_hole_window_seconds=3600,
    )

    finalizer.process(
        _source(captured_ms=start, ring=ring),
        owner="worker-1",
        source_alias="gov",
    )

    assert [call[1] for call in publisher.calls] == ["2026/08/07/10"]


def test_finalizer_persists_shared_marker_winner_over_owa_proposal():
    start = _utc_ms(2026, 8, 7, 10, 20)
    clock = Clock(start + 4 * 3_600_000)
    publisher = FakePublisher(partition_winners={
        ("gov", "DEV", "2026/08/07/10"): 3600,
    })
    finalizer, ledger = _build(
        clock,
        publisher=publisher,
        archive_hole_window_seconds=3600,
        archive_partition_cutover_ms=_utc_ms(2026, 8, 7, 10),
        archive_post_cutover_window_seconds=900,
        archive_non_owa_hole_window_seconds=3600,
    )

    result = finalizer.process(
        _source(captured_ms=start, ring="owa"),
        owner="worker-1",
        source_alias="gov",
    )

    assert [call[1] for call in publisher.calls] == ["2026/08/07/10"]
    proofs = ledger.require(result.source_key)["expected_hour_proofs"]
    assert [proof["hour_key"] for proof in proofs] == ["2026/08/07/10"]
    assert publisher.partition_resolutions == [
        ("gov", "DEV", "2026/08/07/10", 900)
    ]


def test_mixed_hourly_and_quarter_catalog_evidence_fails_closed():
    start = _utc_ms(2026, 8, 7, 0, 20)
    clock = Clock(start + 4 * 3_600_000)
    publisher = FakePublisher(partition_evidence={
        ("DEV", "2026/08/07/00"): (
            "2026/08/07/00",
            "2026/08/07/00-1500",
            "2026/08/07/00-3000",
            "2026/08/07/00-4500",
        ),
    })
    recovery = FakeRecovery()
    finalizer, _ = _build(
        clock, publisher=publisher, recovery=recovery
    )

    with pytest.raises(ArchivePartitionConflict, match="both hourly and 15-minute"):
        finalizer.process(
            _source(captured_ms=start), owner="worker-1", source_alias="gov"
        )

    assert publisher.calls == []
    assert recovery.preserved == 0


def test_partition_identities_cannot_change_across_retry():
    start = _utc_ms(2026, 8, 7, 10, 20)
    clock = Clock(start + 4 * 3_600_000)
    publisher = FakePublisher(fail_hour="2026/08/07/10")
    recovery = FakeRecovery()
    finalizer, ledger = _build(
        clock, publisher=publisher, recovery=recovery
    )
    source = _source(captured_ms=start)

    with pytest.raises(RuntimeError, match="injected hourly failure"):
        finalizer.process(source, owner="worker-1", source_alias="gov")
    source_key = canonical_source_key(
        source.ref.account,
        source.ref.container,
        source.ref.name,
        source.ref.generation,
    )
    assert ledger.require(source_key)["expected_hour_proofs"][0]["hour_key"] == (
        "2026/08/07/10"
    )

    # An external 15-minute row appearing after the first plan must not silently
    # redirect the same immutable source into a second canonical identity.
    publisher.partition_evidence[("DEV", "2026/08/07/10")] = (
        "2026/08/07/10-1500",
    )
    publisher.fail_hour = ""
    with pytest.raises(LedgerConflict, match="expected_hour_proofs changed"):
        finalizer.process(source, owner="worker-1", source_alias="gov")

    assert recovery.preserved == 0


def test_all_historical_multi_hour_source_publishes_canonical_and_zero_redis():
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 3 * 3_600_000)
    publisher = FakePublisher()
    admission = FakeAdmission()
    recovery = FakeRecovery()
    finalizer, ledger = _build(
        clock, publisher=publisher, admission=admission, recovery=recovery
    )
    source = _source(captured_ms=start, seconds=3_700)

    result = finalizer.process(source, owner="worker-1", source_alias="gov")

    assert result.state == "raw_archived"
    assert result.queue_ack_allowed
    assert admission.events == []
    assert [(hour, count) for _, hour, count in publisher.calls] == [
        ("2026/08/08/10", 720),
        ("2026/08/08/11", 20),
    ]
    assert result.hours_reconciled == 2
    assert recovery.preserved == 1
    assert ledger.reconciliation(result.source_key)["event_documents"] == 0


def test_explicit_archive_only_suppresses_recent_redis_but_commits_archive():
    now = _utc_ms(2026, 8, 8, 12)
    clock = Clock(now)
    publisher = FakePublisher()
    admission = FakeAdmission()
    finalizer, ledger = _build(
        clock, publisher=publisher, admission=admission
    )

    result = finalizer.process(
        _source(captured_ms=now - 60_000),
        owner="outage-backfill",
        source_alias="gov",
        allow_live=False,
    )

    assert result.state == "raw_archived"
    assert admission.events == []
    assert len(publisher.calls) == 1
    summary = ledger.require(result.source_key)
    assert summary["expected_recent_events"] == 0
    assert summary["settled_recent_events"] == 0


def test_mixed_age_source_only_admits_intervals_eligible_at_acceptance():
    now = _utc_ms(2026, 8, 8, 12)
    start = now - 31 * 60_000
    clock = Clock(now)
    admission = FakeAdmission()
    finalizer, _ = _build(clock, admission=admission)
    result = finalizer.process(
        _source(captured_ms=start, seconds=10 * 60),
        owner="worker-1",
        source_alias="gov",
    )
    assert len(admission.events) == 108
    assert result.recent_events_settled == 108
    assert all(event.fields(eligible_until_ms=event.captured_ms + 1_800_000)[
        "archive_mode"
    ] == "blob_source" for event in admission.events)


def test_all_voice_hour_is_ledger_disposition_without_new_manifest():
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 2 * 3_600_000)
    publisher = FakePublisher()
    finalizer, ledger = _build(
        clock, publisher=publisher, voice=Voice(score=1.0)
    )
    result = finalizer.process(
        _source(captured_ms=start, seconds=10),
        owner="worker-1",
        source_alias="gov",
    )
    assert publisher.calls == []
    hour = ledger.reconciliation(result.source_key)["hours"][0]
    assert hour["disposition"] == "policy_omitted"
    assert hour["voice_omitted_intervals"] == 2


def test_truncated_same_hour_iterator_cannot_complete_or_ack(monkeypatch):
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 2 * 3_600_000)
    publisher = FakePublisher()
    recovery = FakeRecovery()
    finalizer, ledger = _build(
        clock, publisher=publisher, recovery=recovery
    )
    source = _source(captured_ms=start, seconds=10)
    original = DecodedPacket.iter_intervals

    def truncate(packet):
        yield next(original(packet))

    monkeypatch.setattr(DecodedPacket, "iter_intervals", truncate)

    with pytest.raises(IncompleteSource, match="does not match descriptor"):
        finalizer.process(source, owner="worker-1", source_alias="gov")

    source_key = canonical_source_key(
        source.ref.account,
        source.ref.container,
        source.ref.name,
        source.ref.generation,
    )
    summary = ledger.require(source_key)
    assert summary["expected_hour_proofs"][0]["expected_intervals"] == 2
    assert summary["decode_verified"] is False
    assert summary["state"] != "complete"
    assert not ledger.ack_allowed(source_key)
    assert publisher.calls == []
    assert recovery.preserved == 0


def test_leading_voice_omission_preserves_full_source_soh_window():
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 2 * 3_600_000)
    publisher = FakePublisher()
    finalizer, _ = _build(
        clock,
        publisher=publisher,
        voice=SequenceVoice([1.0, 0.0]),
    )

    finalizer.process(
        _source(captured_ms=start, seconds=10),
        owner="worker-1",
        source_alias="gov",
    )

    assert len(publisher.buckets) == 1
    bucket = publisher.buckets[0]
    assert [burst.captured_ms for burst in bucket.bursts] == [start + 5_000]
    assert bucket.soh_window_first_captured_ms == start
    assert bucket.soh_window_last_captured_ms == start + 5_000


def test_retained_flac_working_set_limit_fails_before_publication():
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 2 * 3_600_000)
    publisher = FakePublisher()
    recovery = FakeRecovery()
    finalizer, _ = _build(
        clock,
        publisher=publisher,
        recovery=recovery,
        max_hour_working_set_bytes=1,
    )

    with pytest.raises(InvalidAudioError, match="working-set limit"):
        finalizer.process(
            _source(captured_ms=start), owner="worker-1", source_alias="gov"
        )

    assert publisher.calls == []
    assert recovery.preserved == 0


def test_retained_pcm_limit_fails_before_publication_and_retains_source():
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 2 * 3_600_000)
    publisher = FakePublisher()
    recovery = FakeRecovery()
    finalizer, ledger = _build(
        clock,
        publisher=publisher,
        recovery=recovery,
        max_archive_pcm_bytes=100,
    )
    source = _source(captured_ms=start, seconds=10, sample_rate=10)

    with pytest.raises(InvalidAudioError, match="archive PCM.*partition limit"):
        finalizer.process(source, owner="worker-1", source_alias="gov")

    source_key = canonical_source_key(
        source.ref.account,
        source.ref.container,
        source.ref.name,
        source.ref.generation,
    )
    summary = ledger.require(source_key)
    assert summary["committed_hours"] == 0
    assert summary["state"] != "complete"
    assert not ledger.ack_allowed(source_key)
    assert publisher.calls == []
    assert recovery.preserved == 0


def test_retry_after_partial_hour_commit_skips_proven_hour_and_finishes():
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 3 * 3_600_000)
    publisher = FakePublisher(fail_hour="2026/08/08/11")
    recovery = FakeRecovery()
    finalizer, ledger = _build(clock, publisher=publisher, recovery=recovery)
    source = _source(captured_ms=start, seconds=3_700)

    with pytest.raises(RuntimeError, match="injected hourly failure"):
        finalizer.process(source, owner="worker-1", source_alias="gov")
    assert [call[1] for call in publisher.calls] == [
        "2026/08/08/10", "2026/08/08/11"
    ]
    assert recovery.preserved == 0

    publisher.fail_hour = ""
    result = finalizer.process(source, owner="worker-1", source_alias="gov")
    assert [call[1] for call in publisher.calls] == [
        "2026/08/08/10", "2026/08/08/11", "2026/08/08/11"
    ]
    assert ledger.reconciliation(result.source_key)["hour_documents"] == 2
    assert recovery.preserved == 1


def test_retry_repairs_legacy_child_with_short_summary_before_resume_skip():
    class LegacySplitCrashStore(MemoryDocumentStore):
        def __init__(self):
            super().__init__()
            self.fail_once = True

        def write_child_and_summary(self, source_key, **kwargs):
            if self.fail_once and kwargs["child"]["kind"] == "hour":
                self.fail_once = False
                child = dict(kwargs["child"])
                child.pop("summary_counted", None)
                self.create(source_key, child)
                raise RuntimeError("legacy split-write crash")
            return super().write_child_and_summary(source_key, **kwargs)

    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 2 * 3_600_000)
    publisher = FakePublisher()
    store = LegacySplitCrashStore()
    finalizer, ledger = _build(clock, publisher=publisher, store=store)
    source = _source(captured_ms=start)

    with pytest.raises(RuntimeError, match="legacy split-write crash"):
        finalizer.process(source, owner="worker-1", source_alias="gov")
    source_key = canonical_source_key(
        source.ref.account,
        source.ref.container,
        source.ref.name,
        source.ref.generation,
    )
    assert ledger.require(source_key)["committed_hours"] == 0
    assert len(publisher.calls) == 1

    result = finalizer.process(source, owner="worker-1", source_alias="gov")

    assert result.state == "raw_archived"
    assert ledger.require(source_key)["committed_hours"] == 1
    assert ledger.reconciliation(source_key)["hours"][0]["summary_counted"] is True
    assert len(publisher.calls) == 1


def test_soh_failure_retains_source_and_never_attempts_recovery_disposition():
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 2 * 3_600_000)
    recovery = FakeRecovery()
    finalizer, _ = _build(clock, soh=FakeSoh(fail=True), recovery=recovery)
    with pytest.raises(RuntimeError, match="SOH failure"):
        finalizer.process(
            _source(captured_ms=start), owner="worker-1", source_alias="gov"
        )
    assert recovery.preserved == 0


def test_invalid_capture_time_cannot_reach_archive_or_redis():
    now = _utc_ms(2026, 8, 8, 12)
    clock = Clock(now)
    publisher = FakePublisher()
    admission = FakeAdmission()
    finalizer, _ = _build(clock, publisher=publisher, admission=admission)
    with pytest.raises(SourceClockInvalid):
        finalizer.process(
            _source(captured_ms=now + 3_600_000),
            owner="worker-1",
            source_alias="gov",
        )
    assert publisher.calls == []
    assert admission.events == []


def test_shadow_uses_distinct_ledger_and_never_admits_or_retains_source():
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 2 * 3_600_000)
    admission = FakeAdmission()
    recovery = FakeRecovery()
    finalizer, _ = _build(
        clock,
        mode=FinalizerMode.SHADOW,
        admission=admission,
        recovery=recovery,
    )
    result = finalizer.process(_source(captured_ms=start), owner="shadow-worker")
    assert not result.authoritative
    assert result.queue_ack_allowed
    assert admission.events == []
    assert recovery.preserved == 0


def test_complete_retry_runs_only_recovery_after_crash_at_copy_boundary():
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 2 * 3_600_000)

    class FailOnceRecovery(FakeRecovery):
        def preserve(self, source):
            super().preserve(source)
            if self.preserved == 1:
                raise RuntimeError("copy interrupted")
            return super().preserve(source)

    recovery = FailOnceRecovery()
    publisher = FakePublisher()
    voice = Voice()
    finalizer, _ = _build(
        clock, publisher=publisher, voice=voice, recovery=recovery
    )
    source = _source(captured_ms=start)
    with pytest.raises(RuntimeError, match="copy interrupted"):
        finalizer.process(source, owner="worker-1", source_alias="gov")
    publish_count = len(publisher.calls)
    voice_count = voice.calls

    result = finalizer.process(source, owner="worker-1", source_alias="gov")
    assert result.queue_ack_allowed
    assert len(publisher.calls) == publish_count
    assert voice.calls == voice_count


def test_recovery_is_durably_recorded_before_optional_archive_tiering():
    start = _utc_ms(2026, 8, 8, 10)
    clock = Clock(start + 2 * 3_600_000)
    recovery = FakeRecovery()
    finalizer, ledger = _build(
        clock,
        recovery=recovery,
        tier_recovery_enabled=True,
    )

    result = finalizer.process(
        _source(captured_ms=start), owner="worker-1", source_alias="gov"
    )

    assert recovery.tiered == 1
    assert result.state == "raw_archived"
    summary = ledger.require(result.source_key)
    assert summary["recovery_verified"] is True
    assert summary["state"] == "raw_archived"
