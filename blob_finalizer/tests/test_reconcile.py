from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from blob_finalizer.ledger import (
    LedgerError,
    MemoryDocumentStore,
    SourceLedger,
    canonical_source_key,
)
from blob_finalizer.queue import QueueJob, parse_queue_job
from blob_finalizer.reconcile import (
    SourceReconciler,
    SourceReconciliationError,
)
from blob_finalizer.runtime import FinalizerMode
from blob_finalizer.worker import SourceBinding, SourceRoute


def _route(alias="gov-primary", generation_protection="write_once"):
    return SourceRoute(
        alias=alias,
        account="govaccount",
        container="landing",
        account_url="https://govaccount.blob.core.windows.net/",
        generation_protection=generation_protection,
    )


def _blob(
    name="older/packet.zip",
    *,
    etag='"etag-1"',
    version_id="",
    size=7,
    last_modified=datetime(2020, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
):
    return SimpleNamespace(
        name=name,
        etag=etag,
        version_id=version_id,
        size=size,
        last_modified=last_modified,
    )


class PageIterator:
    def __init__(self, items, limit, continuation_token):
        self.items = items
        self.limit = limit
        self.offset = int(continuation_token or 0)
        self.continuation_token = continuation_token
        self.used = False

    def __iter__(self):
        return self

    def __next__(self):
        if self.used or self.offset >= len(self.items):
            raise StopIteration
        self.used = True
        end = min(len(self.items), self.offset + self.limit)
        page = self.items[self.offset:end]
        self.continuation_token = str(end) if end < len(self.items) else None
        return iter(page)


class ItemPaged:
    def __init__(self, container, limit):
        self.container = container
        self.limit = limit

    def by_page(self, continuation_token=None):
        return PageIterator(
            self.container.items, self.limit, continuation_token
        )


class Container:
    def __init__(self, items):
        self.items = list(items)
        self.list_calls = []
        self.failure = None

    def list_blobs(self, *, results_per_page, include=None):
        self.list_calls.append((results_per_page, include))
        if self.failure is not None:
            raise self.failure
        return ItemPaged(self, results_per_page)


class Queue:
    def __init__(self):
        self.messages = []
        self.failure = None

    def send_message(self, content):
        if self.failure is not None:
            raise self.failure
        self.messages.append(content)


class Ledger:
    def __init__(self):
        self.summaries = {}
        self.dispatched = set()
        self.claims = set()
        self.failure = None

    def find(self, source_key):
        if self.failure is not None:
            raise self.failure
        return self.summaries.get(source_key)

    def ack_allowed(self, source_key):
        summary = self.summaries[source_key]
        return summary.get("state") in {"raw_archived", "raw_deleted"} or (
            summary.get("state") == "quarantined"
            and summary.get("quarantine_verified") is True
        )

    def claim_dispatch(self, *, source_key, owner, **_kwargs):
        if source_key in self.dispatched or source_key in self.claims:
            return None
        self.claims.add(source_key)
        return SimpleNamespace(source_key=source_key, owner=owner, epoch="claim")

    def complete_dispatch(self, claim):
        self.claims.remove(claim.source_key)
        self.dispatched.add(claim.source_key)

    def fail_dispatch(self, claim):
        self.claims.remove(claim.source_key)


def _scanner(
    container,
    queue,
    ledger,
    *,
    mode=FinalizerMode.ACTIVE,
    page_size=100,
    max_blobs=1000,
    max_jobs=100,
    generation_protection="write_once",
    delete_landing_enabled=False,
    delete_source_allowlist=(),
):
    binding = SourceBinding(
        _route(generation_protection=generation_protection), container
    )
    return SourceReconciler(
        sources={"gov-primary": binding},
        source_allowlist=("gov-primary",),
        queue_client=queue,
        ledger=ledger,
        mode=mode,
        owner="scanner-1",
        list_page_size=page_size,
        max_blobs_per_pass=max_blobs,
        max_jobs_per_pass=max_jobs,
        claim_ttl_ms=300_000,
        retry_after_ms=21_600_000,
        delete_landing_enabled=delete_landing_enabled,
        delete_source_allowlist=delete_source_allowlist,
    )


def _archived_summary(item, *, cleanup_status="pending"):
    job = QueueJob(
        account="govaccount",
        container="landing",
        name=item.name,
        source_alias="gov-primary",
        size_bytes=item.size,
        etag=item.etag,
        version_id=item.version_id,
    )
    source_key = canonical_source_key(
        job.account, job.container, job.name, job.source.generation
    )
    return source_key, {
        "state": "raw_archived",
        "cleanup_status": cleanup_status,
        "account": job.account,
        "container": job.container,
        "blob_name": job.name,
        "immutable_version": job.source.generation,
        "source_size_bytes": job.size_bytes,
    }


def test_old_blob_is_enqueued_as_complete_immutable_job_without_age_filter():
    container = Container([_blob()])
    queue = Queue()
    scanner = _scanner(container, queue, Ledger())

    result = scanner.scan_once()

    assert result.blobs_scanned == 1
    assert result.jobs_enqueued == 1
    job = parse_queue_job(queue.messages[0])
    assert job.account == "govaccount"
    assert job.container == "landing"
    assert job.name == "older/packet.zip"
    assert job.source_alias == "gov-primary"
    assert job.size_bytes == 7
    assert job.etag == '"etag-1"'
    assert job.version_id == ""
    assert job.uploaded_ms == 1_577_934_245_000


def test_ackable_terminal_generation_is_skipped_from_queue():
    item = _blob()
    container = Container([item])
    queue = Queue()
    ledger = Ledger()
    source_key, summary = _archived_summary(item)
    ledger.summaries[source_key] = summary

    result = _scanner(container, queue, ledger).scan_once()

    assert result.terminal_skipped == 1
    assert result.jobs_enqueued == 0
    assert queue.messages == []


def test_selected_raw_archived_backlog_is_requeued_for_cleanup():
    item = _blob()
    container = Container([item])
    queue = Queue()
    ledger = Ledger()
    source_key, summary = _archived_summary(item)
    ledger.summaries[source_key] = summary

    result = _scanner(
        container,
        queue,
        ledger,
        delete_landing_enabled=True,
        delete_source_allowlist=(source_key,),
    ).scan_once()

    assert result.jobs_enqueued == 1
    assert result.terminal_skipped == 0
    assert parse_queue_job(queue.messages[0]).etag == item.etag


def test_non_selected_raw_archived_backlog_remains_terminal():
    item = _blob()
    container = Container([item])
    queue = Queue()
    ledger = Ledger()
    source_key, summary = _archived_summary(item)
    ledger.summaries[source_key] = summary

    result = _scanner(
        container,
        queue,
        ledger,
        delete_landing_enabled=True,
        delete_source_allowlist=("some-other-source-key",),
    ).scan_once()

    assert result.terminal_skipped == 1
    assert result.jobs_enqueued == 0
    assert queue.messages == []


def test_wildcard_selects_archived_backlog_but_ineligible_cleanup_stays_terminal():
    selected = _blob(name="older/selected.zip", etag='"etag-selected"')
    ineligible = _blob(name="older/ineligible.zip", etag='"etag-ineligible"')
    container = Container([selected, ineligible])
    queue = Queue()
    ledger = Ledger()
    selected_key, selected_summary = _archived_summary(selected)
    ineligible_key, ineligible_summary = _archived_summary(
        ineligible, cleanup_status="ineligible"
    )
    ledger.summaries[selected_key] = selected_summary
    ledger.summaries[ineligible_key] = ineligible_summary

    result = _scanner(
        container,
        queue,
        ledger,
        delete_landing_enabled=True,
        delete_source_allowlist=("*",),
    ).scan_once()

    assert result.jobs_enqueued == 1
    assert result.terminal_skipped == 1
    assert parse_queue_job(queue.messages[0]).name == selected.name


def test_cleanup_allowlist_does_not_requeue_when_deletion_is_disabled():
    item = _blob()
    container = Container([item])
    queue = Queue()
    ledger = Ledger()
    source_key, summary = _archived_summary(item)
    ledger.summaries[source_key] = summary

    result = _scanner(
        container,
        queue,
        ledger,
        delete_landing_enabled=False,
        delete_source_allowlist=(source_key,),
    ).scan_once()

    assert result.terminal_skipped == 1
    assert result.jobs_enqueued == 0
    assert queue.messages == []


def test_same_name_mutation_enqueues_distinct_generation_identities():
    container = Container([_blob(etag='"etag-1"')])
    queue = Queue()
    scanner = _scanner(container, queue, Ledger())

    scanner.scan_once()
    container.items = [_blob(etag='"etag-2"', size=9)]
    scanner.scan_once()

    jobs = [parse_queue_job(message) for message in queue.messages]
    assert [job.etag for job in jobs] == ['"etag-1"', '"etag-2"']
    assert [job.size_bytes for job in jobs] == [7, 9]
    assert jobs[0].source.generation != jobs[1].source.generation
    assert canonical_source_key(
        jobs[0].account,
        jobs[0].container,
        jobs[0].name,
        jobs[0].source.generation,
    ) != canonical_source_key(
        jobs[1].account,
        jobs[1].container,
        jobs[1].name,
        jobs[1].source.generation,
    )


def test_versioning_route_enumerates_overwritten_and_deleted_generations():
    container = Container([
        _blob(etag='"etag-current"', version_id="version-current", size=9),
        _blob(etag='"etag-old"', version_id="version-old", size=7),
    ])
    queue = Queue()

    result = _scanner(
        container,
        queue,
        Ledger(),
        generation_protection="versioning",
    ).scan_once()

    assert result.jobs_enqueued == 2
    assert container.list_calls == [(100, ["versions", "deleted"])]
    jobs = [parse_queue_job(message) for message in queue.messages]
    assert [job.version_id for job in jobs] == [
        "version-current",
        "version-old",
    ]
    assert jobs[0].source.generation != jobs[1].source.generation


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"etag": "", "version_id": ""}, "no immutable generation"),
        ({"size": None}, "no valid size"),
    ],
)
def test_missing_generation_or_size_fails_closed_without_mutable_job(
    overrides, match
):
    container = Container([_blob(**overrides)])
    queue = Queue()

    with pytest.raises(SourceReconciliationError, match=match):
        _scanner(container, queue, Ledger()).scan_once()

    assert queue.messages == []


def test_list_failure_does_not_advance_and_retry_enqueues_same_old_blob():
    container = Container([_blob()])
    container.failure = RuntimeError("list unavailable")
    queue = Queue()
    scanner = _scanner(container, queue, Ledger())

    with pytest.raises(SourceReconciliationError, match="listing failed"):
        scanner.scan_once()
    assert queue.messages == []

    container.failure = None
    assert scanner.scan_once().jobs_enqueued == 1
    assert parse_queue_job(queue.messages[0]).name == "older/packet.zip"


def test_queue_failure_keeps_page_retryable_and_never_downgrades_identity():
    container = Container([_blob(version_id="version-1")])
    queue = Queue()
    queue.failure = RuntimeError("queue unavailable")
    scanner = _scanner(container, queue, Ledger())

    with pytest.raises(SourceReconciliationError, match="enqueue failed"):
        scanner.scan_once()
    assert queue.messages == []

    queue.failure = None
    scanner.scan_once()
    job = parse_queue_job(queue.messages[0])
    assert job.version_id == "version-1"
    assert job.etag == '"etag-1"'


def test_ledger_failure_stops_page_without_queueing_uncertain_generation():
    ledger = Ledger()
    ledger.failure = LedgerError("Cosmos unavailable")
    queue = Queue()

    with pytest.raises(LedgerError, match="Cosmos unavailable"):
        _scanner(Container([_blob()]), queue, ledger).scan_once()

    assert queue.messages == []


def test_page_and_pass_bounds_advance_through_large_container():
    container = Container([
        _blob(name=f"older/{index}.zip", etag=f'"etag-{index}"')
        for index in range(5)
    ])
    queue = Queue()
    scanner = _scanner(
        container,
        queue,
        Ledger(),
        page_size=2,
        max_blobs=3,
        max_jobs=3,
    )

    first = scanner.scan_once()
    second = scanner.scan_once()
    third = scanner.scan_once()

    assert (first.blobs_scanned, first.jobs_enqueued) == (2, 2)
    assert (second.blobs_scanned, second.jobs_enqueued) == (2, 2)
    assert (third.blobs_scanned, third.jobs_enqueued) == (1, 1)
    assert container.list_calls == [(2, None), (2, None), (2, None)]
    assert [parse_queue_job(value).name for value in queue.messages] == [
        "older/0.zip",
        "older/1.zip",
        "older/2.zip",
        "older/3.zip",
        "older/4.zip",
    ]


def test_pending_generation_has_durable_retry_suppression_then_retries_later():
    class Clock:
        def __init__(self):
            self.value = 1_000_000

        def __call__(self):
            return self.value

    clock = Clock()
    store = MemoryDocumentStore()
    ledger = SourceLedger(store, clock_ms=clock)
    container = Container([_blob()])
    queue = Queue()

    first_worker = _scanner(container, queue, ledger)
    assert first_worker.scan_once().jobs_enqueued == 1

    # A new process has no in-memory cursor/cache, but the Cosmos-equivalent
    # dispatch document still suppresses queue amplification for a long job.
    restarted_worker = _scanner(container, queue, ledger)
    for _ in range(100):
        result = restarted_worker.scan_once()
        assert result.jobs_enqueued == 0
        assert result.retry_suppressed == 1
    assert len(queue.messages) == 1

    clock.value += 21_600_001
    assert restarted_worker.scan_once().jobs_enqueued == 1
    assert len(queue.messages) == 2
