from __future__ import annotations

import pytest

from blob_finalizer.ledger import (
    CosmosDocumentStore,
    HourDisposition,
    HourExpectation,
    IncompleteSource,
    InvalidTransition,
    LeaseLost,
    LedgerConflict,
    LedgerError,
    MemoryDocumentStore,
    SourceLedger,
    canonical_source_key,
)


class Clock:
    def __init__(self, value: int = 1_000_000) -> None:
        self.value = value

    def __call__(self) -> int:
        return self.value


class FailBeforeAtomicWriteStore(MemoryDocumentStore):
    """Inject a transport-like failure before an atomic batch commits."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_once = True

    def write_child_and_summary(self, source_key: str, **kwargs) -> None:
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("injected batch transport failure")
        super().write_child_and_summary(source_key, **kwargs)


class LegacySplitCrashStore(MemoryDocumentStore):
    """Reproduce the pre-transactional crash after only the child write."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_once = True

    def write_child_and_summary(self, source_key: str, **kwargs) -> None:
        if self.fail_once:
            self.fail_once = False
            child = dict(kwargs["child"])
            child.pop("summary_counted", None)
            self.create(source_key, child)
            raise RuntimeError("injected crash after legacy child create")
        super().write_child_and_summary(source_key, **kwargs)


class StealLeaseBeforeBatchStore(MemoryDocumentStore):
    """Change the summary ETag immediately before the first atomic commit."""

    def __init__(self) -> None:
        super().__init__()
        self.steal_once = True

    def write_child_and_summary(self, source_key: str, **kwargs) -> None:
        if self.steal_once:
            self.steal_once = False
            summary = self.read(source_key, SourceLedger.SUMMARY_ID)
            etag = summary.pop("_etag")
            summary["lease"] = {
                "owner": "worker-b",
                "epoch": "worker-b-epoch",
                "expires_ms": 2_000_000,
            }
            self.replace(source_key, summary, etag)
        super().write_child_and_summary(source_key, **kwargs)


def _received(
    clock: Clock | None = None, store: MemoryDocumentStore | None = None
):
    clock = clock or Clock()
    store = store or MemoryDocumentStore()
    ledger = SourceLedger(store, clock_ms=clock)
    key = canonical_source_key("acct", "inbound", "packet.zip", '"etag-1"')
    ledger.receive(
        source_key=key,
        account="acct",
        container="inbound",
        blob_name="packet.zip",
        immutable_version='"etag-1"',
        source_sha256="a" * 64,
        source_size_bytes=1234,
        raw_metadata={"sender": "gov"},
    )
    return ledger, store, clock, key


def _committed_hour() -> HourDisposition:
    return HourDisposition(
        device_id="DEV-1",
        hour_key="2026/08/08/20",
        expected_intervals=2,
        retained_intervals=1,
        voice_omitted_intervals=1,
        expected_samples=160_000,
        retained_samples=80_000,
        disposition="committed",
        interval_identities_sha256="d" * 64,
        transaction_id="tx-1",
        audio_sha256="b" * 64,
        manifest_path="audio/manifests/prod/DEV-1/2026/08/08/20.json",
        catalog_id_path="audio/prod/DEV-1/2026/08/08/20.flac",
    )


def _hour_expectation(
    *, intervals: int = 2, samples: int = 160_000, digest: str = "d" * 64
) -> HourExpectation:
    return HourExpectation(
        device_id="DEV-1",
        hour_key="2026/08/08/20",
        expected_intervals=intervals,
        expected_samples=samples,
        interval_identities_sha256=digest,
    )


def _raw_archived(
    *, store: MemoryDocumentStore | None = None
):
    ledger, store, clock, key = _received(store=store)
    lease = ledger.acquire(key, "worker", 60_000)
    expectation = _hour_expectation()
    ledger.initialize_work(
        lease, hour_expectations=[expectation], expected_recent_events=0
    )
    ledger.record_hour(lease, _committed_hour())
    ledger.record_soh_history(lease, record_id="DEV-1:1000")
    ledger.record_decode_complete(lease, [expectation])
    ledger.transition(lease, "complete")
    ledger.record_recovery(
        lease,
        recovery_container="raw-recovery",
        recovery_blob="sha256/aa/packet.zip",
        recovery_etag='"recovery-etag"',
        recovery_sha256="a" * 64,
        bytes_verified=1234,
    )
    ledger.transition(lease, "raw_archived")
    return ledger, store, clock, key, lease


def _record_cleanup(ledger: SourceLedger, lease) -> dict:
    return ledger.record_cleanup_verification(
        lease,
        proof_sha256="e" * 64,
        coverage_sha256="f" * 64,
        source_intervals=2,
        retained_intervals=1,
        retained_samples=80_000,
        current_hours=[
            {
                "identity": "DEV-1/2026/08/08/20",
                "device_id": "DEV-1",
                "origin": "gov",
                "hour_key": "2026/08/08/20",
                "manifest_path": (
                    "audio/manifests/prod/DEV-1/2026/08/08/20.json"
                ),
                "catalog_id_path": "audio/prod/DEV-1/2026/08/08/20.flac",
                "transaction_id": "1" * 64,
                "audio_sha256": "b" * 64,
                "manifest_sha256": "c" * 64,
                "archive_pcm_sha256": "d" * 64,
                "catalog_etag": '"catalog-etag"',
                "catalog_document_sha256": "7" * 64,
                "retained_identities_sha256": "8" * 64,
                "voice_omitted_identities_sha256": "9" * 64,
            }
        ],
        soh_record_ids=["DEV-1:1000"],
        soh_documents_sha256="6" * 64,
    )


def _record_delete_hold(ledger: SourceLedger, lease) -> dict:
    return ledger.record_delete_hold(
        lease,
        container="raw-delete-hold",
        blob="sha256/aa/packet.zip",
        etag='"hold-etag"',
        sha256="a" * 64,
        bytes_verified=1234,
    )


def test_source_identity_is_idempotent_but_cannot_be_rebound():
    ledger, _, _, key = _received()
    again = ledger.receive(
        source_key=key,
        account="acct",
        container="inbound",
        blob_name="packet.zip",
        immutable_version='"etag-1"',
        source_sha256="a" * 64,
        source_size_bytes=1234,
    )
    assert again["state"] == "received"

    with pytest.raises(LedgerConflict):
        ledger.receive(
            source_key=key,
            account="acct",
            container="inbound",
            blob_name="packet.zip",
            immutable_version='"etag-1"',
            source_sha256="c" * 64,
            source_size_bytes=1234,
        )


def test_worker_lease_fences_duplicate_and_expired_owner():
    clock = Clock()
    ledger, _, _, key = _received(clock)
    first = ledger.acquire(key, "worker-a", 100)
    with pytest.raises(LedgerConflict):
        ledger.acquire(key, "worker-b", 100)

    clock.value += 101
    second = ledger.acquire(key, "worker-b", 100)
    assert second.epoch != first.epoch
    with pytest.raises(LeaseLost):
        ledger.assert_lease(first)


def test_completion_requires_hours_soh_events_and_recovery_proof():
    ledger, _, _, key = _received()
    lease = ledger.acquire(key, "worker", 60_000)
    ledger.initialize_work(
        lease, hour_expectations=[_hour_expectation()], expected_recent_events=1
    )

    with pytest.raises(IncompleteSource):
        ledger.transition(lease, "archive_committed")
    ledger.record_hour(lease, _committed_hour())
    with pytest.raises(IncompleteSource):
        ledger.transition(lease, "archive_committed")

    ledger.record_soh_history(lease, record_id="DEV-1:1000")
    with pytest.raises(IncompleteSource, match="decoded intervals"):
        ledger.transition(lease, "archive_committed")
    ledger.record_decode_complete(lease, [_hour_expectation()])
    ledger.transition(lease, "archive_committed")
    ledger.transition(lease, "recent_detection_pending")
    with pytest.raises(IncompleteSource):
        ledger.transition(lease, "complete")

    ledger.record_event(
        lease,
        event_id="event-1",
        disposition="delivered",
        stream="audio_bursts",
        redis_id="1-0",
    )
    ledger.transition(lease, "complete")
    assert not ledger.ack_allowed(key)
    with pytest.raises(IncompleteSource):
        ledger.transition(lease, "raw_archived")

    ledger.record_recovery(
        lease,
        recovery_container="recovery",
        recovery_blob="sha256/aa/packet.zip",
        recovery_etag='"recovery-etag"',
        recovery_sha256="a" * 64,
        bytes_verified=1234,
    )
    ledger.transition(lease, "raw_archived")
    assert ledger.ack_allowed(key)


def test_source_deletion_requires_cleanup_and_delete_hold_proofs():
    ledger, store, _, key, lease = _raw_archived()

    with pytest.raises(IncompleteSource, match="canonical cleanup proof"):
        ledger.record_source_deleted(
            lease, deleted=True, already_absent=False
        )

    _record_cleanup(ledger, lease)
    with pytest.raises(IncompleteSource, match="delete-hold proof"):
        ledger.record_source_deleted(
            lease, deleted=True, already_absent=False
        )

    _record_delete_hold(ledger, lease)
    deleted = ledger.record_source_deleted(
        lease, deleted=True, already_absent=False
    )

    assert deleted["state"] == "raw_deleted"
    receipt = store.read(key, "deletion")
    assert receipt["deleted"] is True
    assert receipt["already_absent"] is False
    assert receipt["cleanup_proof_id"] == deleted["cleanup_proof_id"]
    assert receipt["delete_hold_proof_id"] == deleted["delete_hold_proof_id"]


@pytest.mark.parametrize(
    ("kind", "current_method", "pointer_field"),
    [
        ("cleanup", "current_cleanup", "cleanup_proof_id"),
        ("delete_hold", "current_delete_hold", "delete_hold_proof_id"),
    ],
)
def test_current_destructive_proof_rejects_child_identity_mismatch(
    kind, current_method, pointer_field
):
    ledger, store, _, key, lease = _raw_archived()
    _record_cleanup(ledger, lease)
    _record_delete_hold(ledger, lease)
    pointer = ledger.require(key)[pointer_field]
    store.documents[(key, pointer)]["kind"] = f"not-{kind}"

    with pytest.raises(LedgerError, match="identity disagrees"):
        getattr(ledger, current_method)(key)


def test_deletion_receipt_and_summary_commit_atomically_then_retry_idempotently():
    store = FailBeforeAtomicWriteStore()
    store.fail_once = False
    ledger, _, _, key, lease = _raw_archived(store=store)
    _record_cleanup(ledger, lease)
    _record_delete_hold(ledger, lease)

    store.fail_once = True
    with pytest.raises(RuntimeError, match="injected batch transport failure"):
        ledger.record_source_deleted(
            lease, deleted=True, already_absent=False
        )

    assert store.read(key, "deletion") is None
    assert ledger.require(key)["state"] == "raw_archived"

    first = ledger.record_source_deleted(
        lease, deleted=True, already_absent=False
    )
    first_receipt = store.read(key, "deletion")
    retry = ledger.record_source_deleted(
        lease, deleted=True, already_absent=False
    )

    assert first["state"] == retry["state"] == "raw_deleted"
    assert store.read(key, "deletion") == first_receipt
    assert len(list(store.query_kind(key, "deletion"))) == 1

    with pytest.raises(LedgerConflict, match="receipt changed"):
        ledger.record_source_deleted(
            lease, deleted=False, already_absent=True
        )


def test_generic_transition_cannot_claim_source_was_deleted_without_receipt():
    ledger, store, _, key, lease = _raw_archived()
    _record_cleanup(ledger, lease)
    _record_delete_hold(ledger, lease)

    with pytest.raises(InvalidTransition, match="atomic deletion receipt"):
        ledger.transition(lease, "raw_deleted")

    assert ledger.require(key)["state"] == "raw_archived"
    assert store.read(key, "deletion") is None


def test_cleanup_ineligible_source_remains_archived_and_ackable():
    ledger, _, _, key, lease = _raw_archived()

    result = ledger.record_cleanup_ineligible(
        lease, reason="canonical hour was policy omitted"
    )

    assert result["state"] == "raw_archived"
    assert result["cleanup_status"] == "ineligible"
    assert result["cleanup_verified"] is False
    assert ledger.ack_allowed(key)
    with pytest.raises(IncompleteSource, match="canonical cleanup proof"):
        ledger.record_source_deleted(
            lease, deleted=True, already_absent=False
        )


def test_descriptor_hour_proofs_are_retry_stable_and_gate_decode_completion():
    ledger, _, _, key = _received()
    lease = ledger.acquire(key, "worker", 60_000)
    expected = _hour_expectation()
    ledger.initialize_work(
        lease, hour_expectations=[expected], expected_recent_events=0
    )
    ledger.initialize_work(
        lease, hour_expectations=[expected], expected_recent_events=0
    )

    summary = ledger.require(key)
    assert summary["expected_hour_proofs"] == [expected.as_document()]
    assert summary["decode_verified"] is False

    truncated = _hour_expectation(intervals=1, samples=80_000)
    with pytest.raises(IncompleteSource, match="identities/counts/samples"):
        ledger.record_decode_complete(lease, [truncated])
    with pytest.raises(LedgerConflict, match="expected_hour_proofs changed"):
        ledger.initialize_work(
            lease, hour_expectations=[truncated], expected_recent_events=0
        )

    ledger.record_decode_complete(lease, [expected])
    assert ledger.require(key)["decoded_hour_proofs"] == [expected.as_document()]


def test_hour_and_event_retries_do_not_increment_counters_twice():
    ledger, _, _, key = _received()
    lease = ledger.acquire(key, "worker", 60_000)
    ledger.initialize_work(
        lease, hour_expectations=[_hour_expectation()], expected_recent_events=1
    )
    disposition = _committed_hour()
    ledger.record_hour(lease, disposition)
    ledger.record_hour(lease, disposition)
    ledger.record_event(
        lease, event_id="event-1", disposition="expired", stream="audio_bursts"
    )
    ledger.record_event(
        lease, event_id="event-1", disposition="expired", stream="audio_bursts"
    )
    summary = ledger.require(key)
    assert summary["committed_hours"] == 1
    assert summary["settled_recent_events"] == 1


def test_atomic_batch_failure_leaves_no_child_or_counter_and_retry_converges():
    store = FailBeforeAtomicWriteStore()
    ledger, _, _, key = _received(store=store)
    lease = ledger.acquire(key, "worker", 60_000)
    ledger.initialize_work(
        lease, hour_expectations=[_hour_expectation()], expected_recent_events=0
    )

    with pytest.raises(RuntimeError, match="injected batch transport failure"):
        ledger.record_hour(lease, _committed_hour())

    assert list(store.query_kind(key, "hour")) == []
    assert ledger.require(key)["committed_hours"] == 0

    ledger.record_hour(lease, _committed_hour())
    hours = list(store.query_kind(key, "hour"))
    assert len(hours) == 1
    assert hours[0]["summary_counted"] is True
    assert ledger.require(key)["committed_hours"] == 1


def test_atomic_summary_fence_prevents_stale_owner_from_leaving_child():
    store = StealLeaseBeforeBatchStore()
    ledger, _, _, key = _received(store=store)
    lease = ledger.acquire(key, "worker-a", 60_000)
    ledger.initialize_work(
        lease, hour_expectations=[_hour_expectation()], expected_recent_events=0
    )

    with pytest.raises(LeaseLost):
        ledger.record_hour(lease, _committed_hour())

    assert list(store.query_kind(key, "hour")) == []
    assert ledger.require(key)["committed_hours"] == 0


def test_hour_retry_repairs_legacy_crash_between_child_and_summary_writes():
    store = LegacySplitCrashStore()
    ledger, _, _, key = _received(store=store)
    lease = ledger.acquire(key, "worker", 60_000)
    ledger.initialize_work(
        lease, hour_expectations=[_hour_expectation()], expected_recent_events=0
    )

    with pytest.raises(RuntimeError, match="injected crash after legacy child create"):
        ledger.record_hour(lease, _committed_hour())

    legacy = list(store.query_kind(key, "hour"))
    assert len(legacy) == 1
    assert "summary_counted" not in legacy[0]
    assert ledger.require(key)["committed_hours"] == 0
    ledger.record_soh_absent(lease)
    with pytest.raises(IncompleteSource):
        ledger.transition(lease, "archive_committed")

    ledger.record_hour(lease, _committed_hour())
    repaired = list(store.query_kind(key, "hour"))
    assert repaired[0]["summary_counted"] is True
    assert ledger.require(key)["committed_hours"] == 1
    ledger.record_decode_complete(lease, [_hour_expectation()])
    ledger.transition(lease, "archive_committed")


def test_event_retry_repairs_legacy_child_without_double_counting_summary():
    store = LegacySplitCrashStore()
    ledger, _, _, key = _received(store=store)
    lease = ledger.acquire(key, "worker", 60_000)
    ledger.initialize_work(
        lease, hour_expectations=[], expected_recent_events=1
    )

    with pytest.raises(RuntimeError, match="injected crash after legacy child create"):
        ledger.record_event(
            lease, event_id="event-1", disposition="expired", stream="audio_bursts"
        )

    # Model the other old crash boundary: the separate summary update reached
    # Cosmos, but the old child has no marker proving the two were atomic.
    summary = ledger.require(key)
    etag = summary.pop("_etag")
    summary["settled_recent_events"] = 1
    store.replace(key, summary, etag)

    ledger.record_event(
        lease, event_id="event-1", disposition="expired", stream="audio_bursts"
    )
    events = list(store.query_kind(key, "event"))
    assert len(events) == 1
    assert events[0]["summary_counted"] is True
    assert ledger.require(key)["settled_recent_events"] == 1


def test_cosmos_store_uses_same_partition_conditional_transactional_batch():
    class Container:
        def __init__(self) -> None:
            self.calls = []

        def execute_item_batch(self, **kwargs):
            self.calls.append(kwargs)

    container = Container()
    store = CosmosDocumentStore(container)
    child = {"id": "hour:1", "source_key": "source-key", "kind": "hour"}
    summary = {"id": "source", "source_key": "source-key", "kind": "source"}
    store.write_child_and_summary(
        "source-key",
        child=child,
        summary=summary,
        summary_etag='"summary-etag"',
    )

    assert container.calls == [{
        "batch_operations": [
            ("create", (child,)),
            (
                "replace",
                ("source", summary),
                {"if_match_etag": '"summary-etag"'},
            ),
        ],
        "partition_key": "source-key",
    }]


def test_dispatch_fence_suppresses_replicas_and_releases_failed_send_for_retry():
    clock = Clock()
    ledger = SourceLedger(MemoryDocumentStore(), clock_ms=clock)
    kwargs = {
        "source_key": "generation-key",
        "account": "gov",
        "container": "landing",
        "blob_name": "older.zip",
        "source_alias": "gov-primary",
        "immutable_version": '"etag-1"',
        "source_size_bytes": 7,
        "uploaded_ms": 123,
        "claim_ttl_ms": 1_000,
        "retry_after_ms": 10_000,
    }

    first = ledger.claim_dispatch(owner="scanner-a", **kwargs)
    assert first is not None
    assert ledger.claim_dispatch(owner="scanner-b", **kwargs) is None
    ledger.complete_dispatch(first)
    assert ledger.claim_dispatch(owner="scanner-b", **kwargs) is None

    clock.value += 10_001
    retry = ledger.claim_dispatch(owner="scanner-b", **kwargs)
    assert retry is not None
    ledger.fail_dispatch(retry)
    assert ledger.claim_dispatch(owner="scanner-c", **kwargs) is not None


def test_abandoned_dispatch_claim_becomes_retryable_after_short_ttl():
    clock = Clock()
    ledger = SourceLedger(MemoryDocumentStore(), clock_ms=clock)
    kwargs = {
        "source_key": "abandoned-generation",
        "account": "gov",
        "container": "landing",
        "blob_name": "older.zip",
        "source_alias": "gov-primary",
        "immutable_version": '"etag-2"',
        "source_size_bytes": 7,
        "uploaded_ms": 123,
        "claim_ttl_ms": 1_000,
        "retry_after_ms": 10_000,
    }
    assert ledger.claim_dispatch(owner="crashed-scanner", **kwargs) is not None
    clock.value += 1_001
    assert ledger.claim_dispatch(owner="replacement-scanner", **kwargs) is not None


def test_changed_hour_disposition_fails_closed():
    ledger, _, _, key = _received()
    lease = ledger.acquire(key, "worker", 60_000)
    ledger.initialize_work(
        lease, hour_expectations=[_hour_expectation()], expected_recent_events=0
    )
    ledger.record_hour(lease, _committed_hour())
    changed = HourDisposition(**{**_committed_hour().__dict__, "audio_sha256": "c" * 64})
    with pytest.raises(LedgerConflict):
        ledger.record_hour(lease, changed)


def test_policy_omitted_hour_is_ledger_only_and_reconciles():
    omitted = HourDisposition(
        device_id="DEV-1",
        hour_key="2026/08/08/20",
        expected_intervals=3,
        retained_intervals=0,
        voice_omitted_intervals=3,
        expected_samples=240_000,
        retained_samples=0,
        disposition="policy_omitted",
        interval_identities_sha256="e" * 64,
    )
    expectation = _hour_expectation(
        intervals=3, samples=240_000, digest="e" * 64
    )
    ledger, _, _, key = _received()
    lease = ledger.acquire(key, "worker", 60_000)
    ledger.initialize_work(
        lease, hour_expectations=[expectation], expected_recent_events=0
    )
    ledger.record_hour(lease, omitted)
    ledger.record_soh_history(lease, record_id="DEV-1:1000")
    ledger.record_decode_complete(lease, [expectation])
    ledger.transition(lease, "archive_committed")
    assert ledger.reconciliation(key)["hour_documents"] == 1


def test_hour_reconciliation_rejects_silent_loss():
    with pytest.raises(InvalidTransition):
        HourDisposition(
            device_id="D",
            hour_key="2026/08/08/20",
            expected_intervals=2,
            retained_intervals=1,
            voice_omitted_intervals=0,
            expected_samples=10,
            retained_samples=5,
            disposition="committed",
            transaction_id="tx",
            audio_sha256="a" * 64,
            manifest_path="manifest",
            catalog_id_path="catalog",
        ).validate()


def test_state_regression_and_recovery_checksum_mismatch_are_rejected():
    ledger, _, _, key = _received()
    lease = ledger.acquire(key, "worker", 60_000)
    ledger.initialize_work(
        lease, hour_expectations=[], expected_recent_events=0
    )
    ledger.record_soh_history(lease, record_id="D:1")
    ledger.record_decode_complete(lease, [])
    ledger.transition(lease, "complete")
    with pytest.raises(InvalidTransition):
        ledger.transition(lease, "decoding")
    with pytest.raises(LedgerConflict):
        ledger.record_recovery(
            lease,
            recovery_container="recovery",
            recovery_blob="packet.zip",
            recovery_etag='"e"',
            recovery_sha256="f" * 64,
            bytes_verified=1,
        )


def test_quarantine_ack_requires_matching_full_copy_proof():
    ledger, _, _, key = _received()
    lease = ledger.acquire(key, "worker", 60_000)
    ledger.quarantine(lease, reason="invalid ZIP")
    assert not ledger.ack_allowed(key)

    # Use a fresh source because quarantine state is investigation-terminal.
    ledger, _, _, key = _received()
    lease = ledger.acquire(key, "worker", 60_000)
    ledger.record_verified_quarantine(
        lease,
        reason="invalid ZIP",
        container="raw-quarantine",
        blob="sha256/aa/source.zip",
        etag='"q"',
        sha256="a" * 64,
        bytes_verified=1234,
    )
    assert ledger.ack_allowed(key)
