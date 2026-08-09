"""Bounded source listing that closes missed-trigger gaps.

Event Grid and external dispatchers are duplicate wake-up paths, not the source
of truth.  This scanner periodically enumerates every allowlisted landing
container and emits the same immutable :class:`QueueJob` envelope.  Listing is
bounded by page, Blob, and job limits; a process-local continuation token makes
large containers converge over successive passes without loading an unbounded
result set.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from .ledger import SourceLedger, canonical_source_key
from .queue import QueueJob
from .runtime import FinalizerMode


class SourceReconciliationError(RuntimeError):
    """A source listing could not be converted into durable immutable jobs."""


@dataclass(frozen=True)
class ReconciliationPass:
    blobs_scanned: int
    jobs_enqueued: int
    terminal_skipped: int
    retry_suppressed: int
    non_zip_skipped: int
    aliases_scanned: int


def _property(value: Any, *names: str) -> Any:
    for name in names:
        if isinstance(value, Mapping) and name in value:
            return value[name]
        result = getattr(value, name, None)
        if result is not None:
            return result
    return None


class SourceReconciler:
    """Incrementally list trusted containers and enqueue immutable generations."""

    def __init__(
        self,
        *,
        sources: Mapping[str, Any],
        source_allowlist: tuple[str, ...],
        queue_client: Any,
        ledger: SourceLedger,
        mode: FinalizerMode,
        owner: str,
        list_page_size: int,
        max_blobs_per_pass: int,
        max_jobs_per_pass: int,
        claim_ttl_ms: int,
        retry_after_ms: int,
        delete_landing_enabled: bool = False,
        delete_source_allowlist: tuple[str, ...] = (),
    ) -> None:
        if mode is FinalizerMode.DISABLED:
            raise ValueError("a disabled finalizer cannot reconcile sources")
        if min(list_page_size, max_blobs_per_pass, max_jobs_per_pass) < 1:
            raise ValueError("source reconciliation bounds must be positive")
        if not owner or claim_ttl_ms <= 0 or retry_after_ms <= claim_ttl_ms:
            raise ValueError("source reconciliation dispatch retry bounds are unsafe")
        aliases = tuple(sorted(set(source_allowlist)))
        if not aliases:
            raise ValueError("source reconciliation requires an allowlist")
        missing = set(aliases) - set(sources)
        if missing:
            raise ValueError(
                "source reconciliation has no binding for: "
                + ", ".join(sorted(missing))
            )

        self.sources = {alias: sources[alias] for alias in aliases}
        self.aliases = aliases
        self.queue = queue_client
        self.ledger = ledger
        self.mode = mode
        self.owner = owner
        self.list_page_size = int(list_page_size)
        self.max_blobs_per_pass = int(max_blobs_per_pass)
        self.max_jobs_per_pass = int(max_jobs_per_pass)
        self.claim_ttl_ms = int(claim_ttl_ms)
        self.retry_after_ms = int(retry_after_ms)
        self.delete_landing_enabled = bool(delete_landing_enabled)
        self.delete_source_allowlist = tuple(delete_source_allowlist)
        self._continuations: dict[str, str | None] = {
            alias: None for alias in aliases
        }
        self._next_alias = 0

    def _source_key(self, job: QueueJob) -> str:
        generation = job.source.generation
        if self.mode is FinalizerMode.SHADOW:
            generation += "|shadow"
        return canonical_source_key(
            job.account, job.container, job.name, generation
        )

    def _is_terminal(self, job: QueueJob) -> bool:
        source_key = self._source_key(job)
        summary = self.ledger.find(source_key)
        if summary is None:
            return False
        identity = (
            summary.get("account"),
            summary.get("container"),
            summary.get("blob_name"),
            summary.get("immutable_version"),
            summary.get("source_size_bytes"),
        )
        expected = (
            job.account,
            job.container,
            job.name,
            job.source.generation,
            job.size_bytes,
        )
        if identity != expected:
            raise SourceReconciliationError(
                "ledger identity disagrees with listed immutable generation"
            )
        state = summary.get("state")
        cleanup_selected = bool(
            self.delete_landing_enabled
            and (
                "*" in self.delete_source_allowlist
                or source_key in self.delete_source_allowlist
            )
        )
        if (
            self.mode is FinalizerMode.ACTIVE
            and state == "raw_archived"
            and cleanup_selected
        ):
            # A proof-ineligible source remains durably archived in both landing
            # and recovery.  Do not hot-loop it; every other selected archived
            # source must be queued so the verifier can clean old backlog too.
            return summary.get("cleanup_status") == "ineligible"
        if self.ledger.ack_allowed(source_key):
            return True
        return (
            self.mode is FinalizerMode.SHADOW
            and summary.get("state") == "complete"
        )

    @staticmethod
    def _uploaded_ms(value: Any) -> int:
        if not isinstance(value, datetime):
            raise SourceReconciliationError(
                "listed source is missing a last-modified timestamp"
            )
        if value.tzinfo is None or value.utcoffset() is None:
            raise SourceReconciliationError(
                "listed source last-modified timestamp has no timezone"
            )
        result = int(value.astimezone(timezone.utc).timestamp() * 1000)
        if result < 0:
            raise SourceReconciliationError(
                "listed source last-modified timestamp predates the epoch"
            )
        return result

    def _job(self, alias: str, item: Any) -> QueueJob | None:
        binding = self.sources[alias]
        route = binding.route
        name = _property(item, "name")
        if not isinstance(name, str) or not name.strip():
            raise SourceReconciliationError("listed source has no Blob name")
        if not name.lower().endswith(".zip"):
            return None

        size = _property(item, "size", "content_length")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise SourceReconciliationError(
                f"listed source has no valid size: {alias}/{name}"
            )
        etag = _property(item, "etag")
        version_id = _property(item, "version_id", "versionId")
        if etag is None:
            etag = ""
        if version_id is None:
            version_id = ""
        if not isinstance(etag, str) or not isinstance(version_id, str):
            raise SourceReconciliationError(
                f"listed source generation is not text: {alias}/{name}"
            )
        if not etag.strip() and not version_id.strip():
            raise SourceReconciliationError(
                f"listed source has no immutable generation: {alias}/{name}"
            )

        try:
            return QueueJob(
                account=route.account,
                container=route.container,
                name=name,
                source_alias=alias,
                size_bytes=size,
                etag=etag,
                version_id=version_id,
                uploaded_ms=self._uploaded_ms(
                    _property(item, "last_modified", "lastModified")
                ),
            )
        except ValueError as exc:
            raise SourceReconciliationError(
                f"listed source identity is invalid: {alias}/{name}: {exc}"
            ) from exc

    def _list_page(self, alias: str, limit: int) -> tuple[list[Any], str | None]:
        binding = self.sources[alias]
        container = binding.container_client
        continuation = self._continuations[alias]
        try:
            kwargs: dict[str, Any] = {"results_per_page": limit}
            if binding.route.generation_protection == "versioning":
                # Versioning protects overwritten/deleted bytes only if the
                # reconciler enumerates those immutable generations. A plain
                # current-name listing would strand exactly the generation the
                # protection contract promises to recover.
                kwargs["include"] = ["versions", "deleted"]
            listing = container.list_blobs(**kwargs)
            by_page = getattr(listing, "by_page", None)
            if not callable(by_page):
                raise TypeError("Blob listing does not expose bounded pages")
            pages = by_page(continuation_token=continuation)
            try:
                page = next(pages)
            except StopIteration:
                return [], None
            items = list(page)
            next_token = getattr(pages, "continuation_token", None)
        except Exception as exc:
            raise SourceReconciliationError(
                f"source listing failed for alias {alias}"
            ) from exc
        if len(items) > limit:
            raise SourceReconciliationError(
                f"source listing exceeded requested page bound for alias {alias}"
            )
        if next_token is not None and not isinstance(next_token, str):
            raise SourceReconciliationError(
                f"source listing returned an invalid continuation for alias {alias}"
            )
        return items, next_token

    def scan_once(self) -> ReconciliationPass:
        """Scan bounded pages once; any uncertainty stops before cursor advance."""
        scanned = 0
        enqueued = 0
        terminal = 0
        suppressed = 0
        non_zip = 0
        aliases_scanned = 0
        alias_count = len(self.aliases)
        start_alias = self._next_alias

        for offset in range(alias_count):
            if (
                scanned >= self.max_blobs_per_pass
                or enqueued >= self.max_jobs_per_pass
            ):
                break
            alias_index = (start_alias + offset) % alias_count
            alias = self.aliases[alias_index]
            page_limit = min(
                self.list_page_size,
                self.max_blobs_per_pass - scanned,
                self.max_jobs_per_pass - enqueued,
            )
            items, next_token = self._list_page(alias, page_limit)

            # Do not install the continuation until the entire page has been
            # durably queued or deliberately skipped. A mid-page failure then
            # retries the page, producing only safe immutable duplicates.
            for item in items:
                scanned += 1
                job = self._job(alias, item)
                if job is None:
                    non_zip += 1
                    continue
                if self._is_terminal(job):
                    terminal += 1
                    continue
                claim = self.ledger.claim_dispatch(
                    source_key=self._source_key(job),
                    owner=self.owner,
                    account=job.account,
                    container=job.container,
                    blob_name=job.name,
                    source_alias=job.source_alias,
                    immutable_version=job.source.generation,
                    source_size_bytes=job.size_bytes,
                    uploaded_ms=job.uploaded_ms,
                    claim_ttl_ms=self.claim_ttl_ms,
                    retry_after_ms=self.retry_after_ms,
                )
                if claim is None:
                    suppressed += 1
                    continue
                try:
                    self.queue.send_message(job.to_json())
                except Exception as exc:
                    try:
                        self.ledger.fail_dispatch(claim)
                    except Exception as release_exc:
                        raise SourceReconciliationError(
                            f"queue enqueue and dispatch release failed for "
                            f"{alias}/{job.name}"
                        ) from release_exc
                    raise SourceReconciliationError(
                        f"immutable queue enqueue failed for {alias}/{job.name}"
                    ) from exc
                try:
                    self.ledger.complete_dispatch(claim)
                except Exception as exc:
                    raise SourceReconciliationError(
                        f"queue accepted but dispatch completion failed for "
                        f"{alias}/{job.name}"
                    ) from exc
                enqueued += 1

            self._continuations[alias] = next_token
            self._next_alias = (alias_index + 1) % alias_count
            aliases_scanned += 1

        return ReconciliationPass(
            blobs_scanned=scanned,
            jobs_enqueued=enqueued,
            terminal_skipped=terminal,
            retry_suppressed=suppressed,
            non_zip_skipped=non_zip,
            aliases_scanned=aliases_scanned,
        )
