from __future__ import annotations

import base64
import hashlib
import io
import json
from types import SimpleNamespace

import pytest

from archiver.blobstore import ArchivedRevisionRehydrating
from blob_finalizer.config import SourceConfig
from blob_finalizer.finalizer import SourceClockInvalid
from blob_finalizer.ledger import LedgerError, canonical_source_key
from blob_finalizer.models import DownloadedSource
from blob_finalizer.queue import QueueJob, QueueJobError
from blob_finalizer.recovery import LandingDeleteResult
from blob_finalizer.runtime import FinalizerConfig, FinalizerMode, WorkerConfig
from blob_finalizer.source import InvalidAudioError
from blob_finalizer.worker import (
    BlobFinalizerWorker,
    RuntimeConfigurationError,
    SourceBinding,
    SourceRoute,
    WorkerOutcome,
    _consumer_headroom_rules,
    parse_worker_job,
)


def route():
    return SourceRoute(
        alias="gov-primary",
        account="govaccount",
        container="landing",
        account_url="https://govaccount.blob.core.windows.net/",
    )


def test_source_route_rejects_unverified_generation_protection():
    with pytest.raises(RuntimeConfigurationError, match="generation_protection"):
        SourceRoute(
            alias="unsafe",
            account="govaccount",
            container="landing",
            account_url="https://govaccount.blob.core.windows.net/",
            generation_protection="unverified",
        )


class LegacyBlobClient:
    def __init__(self, *, etag='"etag-7"', version_id="", size=7):
        self.properties = SimpleNamespace(
            etag=etag, version_id=version_id, size=size
        )

    def get_blob_properties(self):
        return self.properties


class LegacyContainer:
    def __init__(self, client=None):
        self.client = client or LegacyBlobClient()
        self.calls = []

    def get_blob_client(self, name, *, version_id=None):
        self.calls.append((name, version_id))
        return self.client


def event(*, url=None, subject=None, extra=None):
    value = {
        "id": "event-1",
        "eventType": "Microsoft.Storage.BlobCreated",
        "subject": subject
        or "/blobServices/default/containers/landing/blobs/folder/packet.zip",
        "eventTime": "2026-08-08T12:34:56.123Z",
        "data": {
            "api": "PutBlockList",
            "url": url
            or "https://govaccount.blob.core.windows.net/landing/folder/packet.zip",
            "eTag": '"etag-7"',
            "contentLength": 7,
            "versionId": "",
        },
    }
    value.update(extra or {})
    return value


def test_event_grid_raw_or_base64_is_normalized_with_server_route_alias():
    routes = {"gov-primary": route()}
    expected = parse_worker_job(json.dumps(event()), routes)
    encoded = base64.b64encode(json.dumps(event()).encode()).decode()

    assert parse_worker_job(encoded, routes) == expected
    assert parse_worker_job(json.dumps([event()]), routes) == expected
    assert expected.source_alias == "gov-primary"
    assert expected.account == "govaccount"
    assert expected.container == "landing"
    assert expected.name == "folder/packet.zip"
    assert expected.etag == '"etag-7"'
    assert expected.size_bytes == 7
    assert expected.uploaded_ms == 1_786_192_496_123


def test_event_grid_and_version_scan_share_one_canonical_generation():
    event_job = parse_worker_job(
        json.dumps(event()), {"gov-primary": route()}
    )
    scanned_job = QueueJob(
        account=event_job.account,
        container=event_job.container,
        name=event_job.name,
        source_alias=event_job.source_alias,
        size_bytes=event_job.size_bytes,
        etag='W/"etag-7"',
        version_id="2026-08-08T12:34:56.1234567Z",
        uploaded_ms=event_job.uploaded_ms,
    )

    assert event_job.source.generation == "etag-7"
    assert scanned_job.source.generation == event_job.source.generation
    assert scanned_job.source.source_id == event_job.source.source_id
    assert scanned_job.version_id == "2026-08-08T12:34:56.1234567Z"
    assert canonical_source_key(
        event_job.account,
        event_job.container,
        event_job.name,
        event_job.source.generation,
    ) == canonical_source_key(
        scanned_job.account,
        scanned_job.container,
        scanned_job.name,
        scanned_job.source.generation,
    )


def test_legacy_dispatcher_job_is_generation_verified_for_one_trusted_route():
    container = LegacyContainer()
    binding = SourceBinding(route(), container)

    job = parse_worker_job(
        json.dumps({
            "blob": "folder/packet.zip",
            "up_ms": 1_786_192_496_123,
            "etag": '"etag-7"',
            "version_id": "",
        }),
        {"gov-primary": binding},
    )

    assert job == QueueJob(
        account="govaccount",
        container="landing",
        name="folder/packet.zip",
        source_alias="gov-primary",
        size_bytes=7,
        etag='"etag-7"',
        uploaded_ms=1_786_192_496_123,
    )
    assert container.calls == [("folder/packet.zip", None)]


def test_legacy_dispatcher_job_fails_closed_on_ambiguity_or_generation_drift():
    payload = json.dumps({
        "blob": "packet.zip", "up_ms": 1, "etag": '"old"',
        "version_id": "",
    })
    binding = SourceBinding(route(), LegacyContainer())
    with pytest.raises(QueueJobError, match="exactly one"):
        parse_worker_job(payload, {"a": binding, "b": binding})
    with pytest.raises(QueueJobError, match="no longer matches"):
        parse_worker_job(payload, {"gov-primary": binding})


def test_active_consumer_headroom_topology_parses_strict_rules(monkeypatch):
    monkeypatch.setenv(
        "FINALIZER_REDIS_HEADROOM_RULES_JSON",
        json.dumps(
            [
                {
                    "admission_stream": "audio_bursts_owa",
                    "stream": "audio_bursts_owa",
                    "group": "detector",
                    "max_pending": 100,
                    "max_lag_ms": 30_000,
                }
            ]
        ),
    )

    rules = _consumer_headroom_rules()

    assert len(rules) == 1
    assert rules[0].admission_stream == "audio_bursts_owa"
    assert rules[0].group == "detector"


@pytest.mark.parametrize(
    "value,match",
    [
        ([], "at least one"),
        ([{"admission_stream": "audio_bursts"}], "contain exactly"),
        (
            [
                {
                    "admission_stream": "audio_bursts",
                    "stream": "audio_bursts",
                    "group": "ast",
                    "max_pending": True,
                    "max_lag_ms": 30_000,
                }
            ],
            "positive integer",
        ),
    ],
)
def test_active_consumer_headroom_topology_fails_closed(
    monkeypatch, value, match
):
    monkeypatch.setenv(
        "FINALIZER_REDIS_HEADROOM_RULES_JSON", json.dumps(value)
    )

    with pytest.raises(RuntimeConfigurationError, match=match):
        _consumer_headroom_rules()


def test_active_consumer_headroom_topology_rejects_duplicate_group(
    monkeypatch,
):
    rule = {
        "admission_stream": "audio_bursts",
        "stream": "audio_bursts",
        "group": "ast",
        "max_pending": 100,
        "max_lag_ms": 30_000,
    }
    monkeypatch.setenv(
        "FINALIZER_REDIS_HEADROOM_RULES_JSON", json.dumps([rule, rule])
    )

    with pytest.raises(RuntimeConfigurationError, match="duplicate"):
        _consumer_headroom_rules()


def test_worker_config_loads_explicit_source_reconciliation_bounds(monkeypatch):
    monkeypatch.setenv("FINALIZER_RECONCILE_ENABLED", "true")
    monkeypatch.setenv("FINALIZER_RECONCILE_INTERVAL_S", "30")
    monkeypatch.setenv("FINALIZER_RECONCILE_LIST_PAGE_SIZE", "25")
    monkeypatch.setenv("FINALIZER_RECONCILE_MAX_BLOBS_PER_PASS", "200")
    monkeypatch.setenv("FINALIZER_RECONCILE_MAX_JOBS_PER_PASS", "50")
    monkeypatch.setenv("FINALIZER_RECONCILE_CLAIM_TTL_S", "120")
    monkeypatch.setenv("FINALIZER_RECONCILE_RETRY_AFTER_S", "7200")

    config = WorkerConfig.from_env()

    assert config.reconcile_enabled is True
    assert config.reconcile_interval_seconds == 30
    assert config.reconcile_list_page_size == 25
    assert config.reconcile_max_blobs_per_pass == 200
    assert config.reconcile_max_jobs_per_pass == 50
    assert config.reconcile_claim_ttl_seconds == 120
    assert config.reconcile_retry_after_seconds == 7200


def test_worker_config_rejects_reconciliation_job_bound_above_blob_bound():
    with pytest.raises(ValueError, match="job bound"):
        WorkerConfig(
            reconcile_max_blobs_per_pass=5,
            reconcile_max_jobs_per_pass=6,
        )


@pytest.mark.parametrize(
    "payload,match",
    [
        (
            event(url="https://govaccount.blob.core.windows.net/landing/packet.zip?sig=x"),
            "trusted source",
        ),
        (
            event(subject="/blobServices/default/containers/other/blobs/folder/packet.zip"),
            "disagree",
        ),
        (event(extra={"source_alias": "attacker"}), "caller-supplied"),
        (
            event(url="https://other.blob.core.windows.net/landing/folder/packet.zip"),
            "trusted source",
        ),
    ],
)
def test_event_grid_rejects_credentials_mismatch_unknown_source_and_alias(payload, match):
    with pytest.raises(ValueError, match=match):
        parse_worker_job(json.dumps(payload), {"gov-primary": route()})


class FakeQueue:
    def __init__(self, content: str | None) -> None:
        self.receive_calls = 0
        self.deleted = []
        self.receipt = "receipt-1"
        self.message = None if content is None else SimpleNamespace(
            id="message-1",
            pop_receipt=self.receipt,
            content=content,
            dequeue_count=1,
        )

    def receive_messages(self, **kwargs):
        self.receive_calls += 1
        assert kwargs["messages_per_page"] == 1
        return iter([] if self.message is None else [self.message])

    def update_message(self, message_id, *, pop_receipt, visibility_timeout):
        assert message_id == "message-1"
        assert pop_receipt == self.receipt
        self.receipt = "receipt-2"
        return {"pop_receipt": self.receipt}

    def delete_message(self, message_id, *, pop_receipt):
        assert pop_receipt == self.receipt
        self.deleted.append((message_id, pop_receipt))


class FakeLedger:
    def __init__(self) -> None:
        self.summaries = {}
        self.quarantine_calls = []
        self.transitions = []

    def receive(self, **kwargs):
        summary = self.summaries.setdefault(
            kwargs["source_key"],
            {
                "state": "received",
                "source_sha256": kwargs["source_sha256"],
                "source_size_bytes": kwargs["source_size_bytes"],
            },
        )
        return summary

    def require(self, source_key):
        try:
            return self.summaries[source_key]
        except KeyError as exc:
            raise LedgerError("unknown source") from exc

    def ack_allowed(self, source_key):
        summary = self.require(source_key)
        return summary["state"] in {"raw_archived", "raw_deleted"} or (
            summary["state"] == "quarantined"
            and summary.get("quarantine_verified") is True
        )

    def acquire(self, source_key, owner, ttl_ms):
        return SimpleNamespace(source_key=source_key, owner=owner, ttl_ms=ttl_ms)

    def transition(self, lease, state):
        self.summaries[lease.source_key]["state"] = state
        self.transitions.append(state)

    def record_verified_quarantine(self, lease, **kwargs):
        summary = self.summaries[lease.source_key]
        summary.update(
            state="quarantined",
            quarantine_verified=True,
            quarantine_blob=kwargs["blob"],
        )
        self.quarantine_calls.append(kwargs)


class FakeFinalizer:
    def __init__(self, ledger, *, failure=None, authoritative=True):
        self.ledger = ledger
        self.failure = failure
        self.authoritative = authoritative
        self.calls = []

    def process(self, source, *, owner, source_alias):
        self.calls.append((source.ref, owner, source_alias))
        if self.failure:
            raise self.failure
        key = "source-key"
        self.ledger.summaries[key] = {
            "state": "raw_archived" if self.authoritative else "complete",
            "recovery_verified": self.authoritative,
            "source_sha256": source.sha256,
            "source_size_bytes": source.size_bytes,
        }
        proof = SimpleNamespace(
            container="raw",
            blob=f"sha256/{source.sha256}.zip",
            etag='"raw"',
            sha256=source.sha256,
            bytes_verified=source.size_bytes,
            purpose="recovery",
        )
        return SimpleNamespace(
            source_key=key,
            state="raw_archived" if self.authoritative else "complete",
            authoritative=self.authoritative,
            queue_ack_allowed=True,
            recovery_proof=proof if self.authoritative else None,
        )


class FakeRecovery:
    def __init__(self, *, quarantine_failure=None):
        self.quarantine_failure = quarantine_failure
        self.quarantined = 0
        self.deleted = 0
        self.preserved = 0

    @staticmethod
    def _proof(source, purpose):
        return SimpleNamespace(
            container="quarantine" if purpose == "quarantine" else "raw",
            blob=f"sha256/{source.sha256}.zip",
            etag='"proof"',
            sha256=source.sha256,
            bytes_verified=source.size_bytes,
            purpose=purpose,
        )

    def preserve(self, source):
        self.preserved += 1
        return self._proof(source, "recovery")

    def quarantine(self, source):
        self.quarantined += 1
        if self.quarantine_failure:
            raise self.quarantine_failure
        return self._proof(source, "quarantine")

    def delete_landing(self, _container, _ref, **kwargs):
        assert kwargs["completion_allowed"]()
        assert kwargs["recovery_proof"].purpose == "recovery"
        self.deleted += 1
        return LandingDeleteResult(deleted=True)


def downloaded(ref, size=7):
    raw = b"payload"[:size]
    return DownloadedSource(
        ref=ref,
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
        file=io.BytesIO(raw),
    )


def build_worker(
    *,
    mode=FinalizerMode.ACTIVE,
    delete=False,
    failure=None,
    quarantine_failure=None,
    queue_content=None,
    reconcile_enabled=True,
    reconciler=None,
    monotonic=None,
    empty_queue=False,
):
    queue = FakeQueue(queue_content or json.dumps(event()))
    if empty_queue:
        queue.message = None
    ledger = FakeLedger()
    recovery = FakeRecovery(quarantine_failure=quarantine_failure)
    finalizer = FakeFinalizer(
        ledger, failure=failure, authoritative=mode is FinalizerMode.ACTIVE
    )
    seen = []

    def download(container, ref, config):
        seen.append((container, ref, config))
        return downloaded(ref)

    if reconcile_enabled and reconciler is None:
        class NoopReconciler:
            @staticmethod
            def scan_once():
                return SimpleNamespace(
                    blobs_scanned=0,
                    jobs_enqueued=0,
                    terminal_skipped=0,
                    retry_suppressed=0,
                    non_zip_skipped=0,
                    aliases_scanned=1,
                )

        reconciler = NoopReconciler()

    cfg = FinalizerConfig(
        mode=mode,
        source_allowlist=("gov-primary",) if mode is not FinalizerMode.DISABLED else (),
        delete_landing_enabled=delete,
        archive_hole_window_seconds=(
            0 if mode is FinalizerMode.DISABLED else 3600
        ),
        archive_non_owa_hole_window_seconds=(
            0 if mode is FinalizerMode.DISABLED else 3600
        ),
    )
    worker = BlobFinalizerWorker(
        cfg,
        WorkerConfig(
            queue_visibility_seconds=120,
            queue_renew_seconds=10,
            reconcile_enabled=reconcile_enabled,
        ),
        SourceConfig(),
        queue_client=queue,
        finalizer=finalizer,
        ledger=ledger,
        recovery=recovery,
        sources={
            "gov-primary": SourceBinding(route(), "landing-container-client")
        },
        owner="worker-1",
        download=download,
        reconciler=reconciler,
        monotonic=monotonic,
    )
    return worker, queue, ledger, recovery, finalizer, seen


def test_disabled_mode_never_receives_a_queue_message():
    worker, queue, *_ = build_worker(mode=FinalizerMode.DISABLED)
    assert worker.run_once() is WorkerOutcome.DISABLED
    assert queue.receive_calls == 0


def test_non_disabled_mode_requires_version_aware_reconciliation():
    with pytest.raises(RuntimeConfigurationError, match="reconciliation"):
        build_worker(reconcile_enabled=False)


def test_active_success_conditionally_downloads_deletes_then_acks():
    worker, queue, ledger, recovery, finalizer, seen = build_worker(delete=True)

    assert worker.run_once() is WorkerOutcome.ACKED
    assert len(seen) == 1
    _, ref, _ = seen[0]
    assert ref.etag == '"etag-7"'
    assert ref.name == "folder/packet.zip"
    assert finalizer.calls[0][2] == "gov-primary"
    assert recovery.deleted == 1
    assert ledger.transitions == ["raw_deleted"]
    assert queue.deleted == [("message-1", "receipt-1")]


def test_terminal_ledger_redelivery_acks_without_redownloading_deleted_landing():
    worker, queue, ledger, recovery, _finalizer, seen = build_worker(delete=True)
    job = parse_worker_job(json.dumps(event()), {"gov-primary": route()})
    key = canonical_source_key(
        job.account, job.container, job.name, job.source.generation
    )
    ledger.summaries[key] = {
        "state": "raw_deleted",
        "account": job.account,
        "container": job.container,
        "blob_name": job.name,
        "immutable_version": job.source.generation,
        "source_size_bytes": job.size_bytes,
        "recovery_verified": True,
    }

    assert worker.run_once() is WorkerOutcome.ACKED
    assert seen == []
    assert recovery.deleted == 0
    assert queue.deleted == [("message-1", "receipt-1")]


def test_transient_publication_failure_never_deletes_or_acks():
    worker, queue, _ledger, recovery, *_ = build_worker(
        failure=RuntimeError("catalog unavailable"), delete=True
    )

    assert worker.run_once() is WorkerOutcome.RETRY
    assert recovery.deleted == 0
    assert recovery.quarantined == 0
    assert queue.deleted == []


def test_archive_rehydration_is_transient_and_never_deletes_or_acks():
    worker, queue, _ledger, recovery, *_ = build_worker(
        failure=ArchivedRevisionRehydrating(
            "committed revision is rehydrate-pending-to-cool"
        ),
        delete=True,
    )

    assert worker.run_once() is WorkerOutcome.RETRY
    assert recovery.deleted == 0
    assert recovery.quarantined == 0
    assert queue.deleted == []


def test_clock_invalid_acks_only_after_verified_quarantine_ledger_proof():
    worker, queue, ledger, recovery, *_ = build_worker(
        failure=SourceClockInvalid("capture timestamp is in the future")
    )

    assert worker.run_once() is WorkerOutcome.QUARANTINED
    assert recovery.quarantined == 1
    assert len(ledger.quarantine_calls) == 1
    assert ledger.quarantine_calls[0]["sha256"]
    assert queue.deleted == [("message-1", "receipt-1")]


def test_archive_working_set_violation_acks_only_after_verified_quarantine():
    worker, queue, ledger, recovery, *_ = build_worker(
        failure=InvalidAudioError("hour working-set limit exceeded")
    )

    assert worker.run_once() is WorkerOutcome.QUARANTINED
    assert recovery.quarantined == 1
    assert len(ledger.quarantine_calls) == 1
    assert ledger.quarantine_calls[0]["bytes_verified"] > 0
    assert queue.deleted == [("message-1", "receipt-1")]


def test_failed_quarantine_verification_leaves_poison_message_for_retry():
    worker, queue, ledger, recovery, *_ = build_worker(
        failure=SourceClockInvalid("bad clock"),
        quarantine_failure=RuntimeError("checksum mismatch"),
    )

    assert worker.run_once() is WorkerOutcome.RETRY
    assert recovery.quarantined == 1
    assert ledger.quarantine_calls == []
    assert queue.deleted == []


def test_invalid_event_grid_job_is_not_downloaded_or_acked():
    payload = event(extra={"source_alias": "caller-value"})
    worker, queue, _ledger, _recovery, _finalizer, seen = build_worker(
        queue_content=json.dumps(payload)
    )

    assert worker.run_once() is WorkerOutcome.RETRY
    assert seen == []
    assert queue.deleted == []


def test_worker_runs_bounded_reconciliation_on_start_and_configured_interval():
    class Reconciler:
        def __init__(self):
            self.calls = 0

        def scan_once(self):
            self.calls += 1
            return SimpleNamespace(
                blobs_scanned=1,
                jobs_enqueued=1,
                terminal_skipped=0,
                retry_suppressed=0,
                non_zip_skipped=0,
                aliases_scanned=1,
            )

    clock = SimpleNamespace(value=10.0)
    reconciler = Reconciler()
    worker, *_ = build_worker(
        reconcile_enabled=True,
        reconciler=reconciler,
        monotonic=lambda: clock.value,
        empty_queue=True,
    )

    assert worker.run_once() is WorkerOutcome.IDLE
    assert worker.run_once() is WorkerOutcome.IDLE
    assert reconciler.calls == 1

    clock.value += 60
    assert worker.run_once() is WorkerOutcome.IDLE
    assert reconciler.calls == 2


def test_worker_rate_limits_reconciliation_failure_and_keeps_queue_polling():
    class Reconciler:
        def __init__(self):
            self.calls = 0

        def scan_once(self):
            self.calls += 1
            raise RuntimeError("listing unavailable")

    clock = SimpleNamespace(value=10.0)
    reconciler = Reconciler()
    worker, queue, *_ = build_worker(
        reconcile_enabled=True,
        reconciler=reconciler,
        monotonic=lambda: clock.value,
        empty_queue=True,
    )

    assert worker.run_once() is WorkerOutcome.RETRY
    assert queue.receive_calls == 1
    assert worker.run_once() is WorkerOutcome.IDLE
    assert queue.receive_calls == 2
    assert reconciler.calls == 1
