"""Single-job Blob Finalizer worker and production dependency wiring.

This boundary retains queue visibility throughout download, publication,
recovery, and optional cleanup. It never acknowledges or deletes a source when
durable completion is uncertain.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import signal
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Any, Callable, Mapping
from urllib.parse import unquote, urlsplit

from archiver.blobstore import BlobStore
from archiver.catalog import AudioCatalog
from archiver.config import Config as ArchiverConfig
from archiver.packager import SemanticBurstConflict
from archiver.publisher import ArchivePublisher

from .admission import (
    ConsumerGroupHeadroomRule,
    LiveAdmissionController,
    RedisHeadroom,
)
from .config import SourceConfig
from .cleanup import (
    CanonicalCleanupPermanentlyIneligible,
    CanonicalCleanupVerifier,
)
from .finalizer import (
    BlobFinalizer,
    FinalizationResult,
    SourceClockInvalid,
    SourceNotAllowed,
)
from .latest_state import RedisLatestState
from .ledger import (
    CosmosDocumentStore,
    LedgerError,
    SourceLedger,
    canonical_source_key,
)
from .models import DownloadedSource, canonical_etag
from .queue import QueueJob, QueueJobError, VisibilityLease, parse_queue_job
from .reconcile import SourceReconciler
from .recovery import RecoveryProof, RecoveryStore
from .runtime import FinalizerConfig, FinalizerMode, WorkerConfig
from .source import (
    GovMetadataResolver,
    InvalidAudioError,
    SourceChangedError,
    SourceError,
    SourceTooLargeError,
    UnsafeArchiveError,
    stream_download,
)
from .voice import build_voice_classifier


log = logging.getLogger("blob_finalizer.worker")
_QUEUE_RECEIVE_FAILED = object()

_COMMITTED_BLOB_APIS = frozenset({
    "CopyBlob",
    "FlushWithClose",
    "PutBlob",
    "PutBlobFromUrl",
    "PutBlockList",
    "SftpCommit",
})


def _status_code(exc: BaseException) -> int | None:
    value = getattr(exc, "status_code", None)
    if value is None:
        value = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


class RuntimeConfigurationError(ValueError):
    """The worker cannot satisfy its safety contract from current settings."""


@dataclass(frozen=True)
class _StorageAuth:
    """Validated, unambiguous Storage auth with secrets redacted from repr."""

    mode: str
    queue_connection_string: str = field(repr=False, default="")
    source_connection_strings: Mapping[str, str] = field(
        repr=False, default_factory=dict
    )
    recovery_connection_string: str = field(repr=False, default="")
    archive_connection_string: str = field(repr=False, default="")
    queue_account_url: str = field(repr=False, default="")
    recovery_account_url: str = field(repr=False, default="")
    archive_account_url: str = field(repr=False, default="")


class WorkerOutcome(str, Enum):
    DISABLED = "disabled"
    IDLE = "idle"
    ACKED = "acked"
    HANDED_OFF = "handed_off"
    QUARANTINED = "quarantined"
    RETRY = "retry"


@dataclass(frozen=True)
class SourceRoute:
    alias: str
    account: str
    container: str
    account_url: str
    generation_protection: str = "write_once"

    def __post_init__(self) -> None:
        for name in ("alias", "account", "container", "account_url"):
            if not str(getattr(self, name)).strip():
                raise RuntimeConfigurationError(
                    f"source route {name} must be a non-empty string"
                )
        if self.generation_protection not in {"versioning", "write_once"}:
            raise RuntimeConfigurationError(
                "source generation_protection must be versioning or write_once"
            )
        parsed = urlsplit(self.account_url)
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise RuntimeConfigurationError(
                "source account_url must not contain credentials, query, or fragment"
            )
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            raise RuntimeConfigurationError("source account_url must be an HTTP URL")
        if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise RuntimeConfigurationError("non-local source account_url must use HTTPS")
        hostname = (parsed.hostname or "").lower()
        if ".blob." in hostname and hostname.split(".", 1)[0] != self.account.lower():
            raise RuntimeConfigurationError(
                "source account_name does not match its Blob endpoint"
            )
        if hostname in {"127.0.0.1", "localhost"}:
            base_parts = [unquote(part) for part in parsed.path.split("/") if part]
            if not base_parts or base_parts[-1] != self.account:
                raise RuntimeConfigurationError(
                    "local Blob endpoint path must end with account_name"
                )

    def accepts(self, job: QueueJob) -> bool:
        return (
            job.source_alias == self.alias
            and job.account == self.account
            and job.container == self.container
        )

    def blob_name_from_event_url(self, value: str) -> str | None:
        """Return a decoded blob name only when ``value`` is under this route."""

        event_url = urlsplit(value)
        base_url = urlsplit(self.account_url)
        if (
            event_url.scheme != base_url.scheme
            or event_url.netloc.lower() != base_url.netloc.lower()
            or event_url.query
            or event_url.fragment
            or event_url.username
            or event_url.password
        ):
            return None
        base_parts = [unquote(part) for part in base_url.path.split("/") if part]
        event_parts = [unquote(part) for part in event_url.path.split("/") if part]
        prefix = [*base_parts, self.container]
        if event_parts[: len(prefix)] != prefix or len(event_parts) <= len(prefix):
            return None
        return "/".join(event_parts[len(prefix) :])


@dataclass(frozen=True)
class SourceBinding:
    route: SourceRoute
    container_client: Any


def _event_time_ms(value: Any) -> int:
    if not isinstance(value, str) or not value.strip():
        raise QueueJobError("Event Grid eventTime is required")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise QueueJobError("Event Grid eventTime is invalid") from exc
    if parsed.tzinfo is None:
        raise QueueJobError("Event Grid eventTime must include a timezone")
    return int(parsed.astimezone(timezone.utc).timestamp() * 1000)


def _message_json(content: Any) -> Any:
    """Decode raw or Azure-Queue-base64 JSON without accepting arbitrary text."""

    if isinstance(content, bytes):
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise QueueJobError("queue message is not UTF-8 or base64 JSON") from exc
    elif isinstance(content, str):
        text = content
    else:
        raise QueueJobError("queue message content must be text")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        try:
            decoded = base64.b64decode(text, validate=True).decode("utf-8")
            return json.loads(decoded)
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise QueueJobError("queue message is not JSON or base64 JSON") from exc


def parse_worker_job(
    content: str | bytes,
    routes: Mapping[str, SourceBinding | SourceRoute],
) -> QueueJob:
    """Normalize a trusted QueueJob, legacy dispatcher job, or BlobCreated event.

    Event Grid supplies no trusted alias. The alias is derived solely by exact
    account URL and container matching against ``FINALIZER_SOURCE_CONFIG_JSON``.
    The pre-Event-Grid government dispatcher emits ``blob/up_ms/etag`` jobs.
    Those are accepted only for one unambiguous configured ``SourceBinding``;
    the finalizer HEADs that exact generation to obtain and verify its size.
    URL credentials, mutable names, and ambiguous routes fail closed.
    """

    value = _message_json(content)
    if isinstance(value, Mapping) and "account" in value:
        return parse_queue_job(json.dumps(value, separators=(",", ":")))
    if isinstance(value, Mapping) and "blob" in value:
        if len(routes) != 1:
            raise QueueJobError(
                "legacy dispatcher jobs require exactly one trusted source route"
            )
        configured = next(iter(routes.values()))
        if not isinstance(configured, SourceBinding):
            raise QueueJobError(
                "legacy dispatcher jobs require a source client for generation verification"
            )
        route = configured.route
        name = value.get("blob")
        etag = value.get("etag", "")
        version_id = value.get("version_id", "")
        uploaded_ms = value.get("up_ms", 0)
        if not isinstance(name, str) or not name.lower().endswith(".zip"):
            raise QueueJobError("legacy dispatcher job requires a .zip blob name")
        if "?" in name or "#" in name or "://" in name:
            raise QueueJobError("legacy dispatcher blob name must not contain credentials")
        if not isinstance(etag, str) or not isinstance(version_id, str):
            raise QueueJobError("legacy dispatcher generation fields must be strings")
        if not etag.strip() and not version_id.strip():
            raise QueueJobError("legacy dispatcher job requires an ETag or version ID")
        if isinstance(uploaded_ms, bool) or not isinstance(uploaded_ms, int):
            raise QueueJobError("legacy dispatcher up_ms must be an integer")
        try:
            blob = configured.container_client.get_blob_client(
                name, version_id=(version_id or None)
            )
            properties = blob.get_blob_properties()
            actual_etag = str(getattr(properties, "etag", "") or "")
            actual_version = str(getattr(properties, "version_id", "") or "")
            size = getattr(properties, "size", None)
        except Exception as exc:
            raise QueueJobError(
                "legacy dispatcher generation could not be verified"
            ) from exc
        if etag and canonical_etag(actual_etag) != canonical_etag(etag):
            raise QueueJobError("legacy dispatcher ETag no longer matches the source")
        if version_id and actual_version != version_id:
            raise QueueJobError("legacy dispatcher version no longer matches the source")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise QueueJobError("legacy dispatcher source size is invalid")
        return QueueJob(
            account=route.account,
            container=route.container,
            name=name,
            source_alias=route.alias,
            size_bytes=size,
            etag=etag or actual_etag,
            version_id=version_id or actual_version,
            uploaded_ms=uploaded_ms,
        )
    if isinstance(value, list):
        if len(value) != 1 or not isinstance(value[0], Mapping):
            raise QueueJobError("queue message must contain exactly one Event Grid event")
        value = value[0]
    if not isinstance(value, Mapping):
        raise QueueJobError("Event Grid queue message must be an object")
    if value.get("eventType") != "Microsoft.Storage.BlobCreated":
        raise QueueJobError("queue event is not Microsoft.Storage.BlobCreated")
    if "source_alias" in value:
        raise QueueJobError("Event Grid caller-supplied source_alias is forbidden")
    data = value.get("data")
    if not isinstance(data, Mapping):
        raise QueueJobError("Event Grid data must be an object")
    if "source_alias" in data:
        raise QueueJobError("Event Grid caller-supplied source_alias is forbidden")
    api = data.get("api")
    if api not in _COMMITTED_BLOB_APIS:
        raise QueueJobError("Event Grid event is not a completed Blob write")
    url = data.get("url")
    if not isinstance(url, str):
        raise QueueJobError("Event Grid data.url is required")

    matches: list[tuple[SourceRoute, str]] = []
    for binding in routes.values():
        route = binding.route if isinstance(binding, SourceBinding) else binding
        name = route.blob_name_from_event_url(url)
        if name is not None:
            matches.append((route, name))
    if len(matches) != 1:
        raise QueueJobError("Event Grid URL does not map to one trusted source")
    route, name = matches[0]

    expected_subject = (
        f"/blobServices/default/containers/{route.container}/blobs/{name}"
    )
    subject = value.get("subject")
    if not isinstance(subject, str) or unquote(subject) != expected_subject:
        raise QueueJobError("Event Grid subject and data.url disagree")
    if not name.lower().endswith(".zip"):
        raise QueueJobError("Blob Finalizer accepts only .zip source objects")

    etag = data.get("eTag", data.get("etag", ""))
    version_id = data.get("versionId", data.get("version_id", ""))
    size = data.get("contentLength", data.get("content_length"))
    if not isinstance(etag, str) or not isinstance(version_id, str):
        raise QueueJobError("Event Grid generation fields must be strings")
    if not etag.strip() and not version_id.strip():
        raise QueueJobError("Event Grid event requires an ETag or version ID")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise QueueJobError("Event Grid contentLength must be a non-negative integer")

    return QueueJob(
        account=route.account,
        container=route.container,
        name=name,
        source_alias=route.alias,
        size_bytes=size,
        etag=etag,
        version_id=version_id,
        uploaded_ms=_event_time_ms(value.get("eventTime")),
    )


class ShadowSohStore:
    """Side-effect-free SOH settlement for isolated shadow comparisons."""

    def write_soh_history(
        self, device_id: str, soh: dict, *, strict: bool = False
    ) -> str:
        del strict
        captured_ms = soh.get("captured_ms")
        if not device_id or not isinstance(captured_ms, int):
            raise ValueError("shadow SOH requires device_id and captured_ms")
        return f"shadow:{device_id}:{captured_ms}"


_PERMANENT_SOURCE_ERRORS = (
    SemanticBurstConflict,
    SourceClockInvalid,
    UnsafeArchiveError,
    InvalidAudioError,
)


class BlobFinalizerWorker:
    """Process at most one queue message at a time in one replica."""

    def __init__(
        self,
        config: FinalizerConfig,
        worker_config: WorkerConfig,
        source_config: SourceConfig,
        *,
        queue_client: Any,
        live_queue_client: Any | None = None,
        finalizer: BlobFinalizer,
        ledger: SourceLedger,
        recovery: RecoveryStore,
        sources: Mapping[str, SourceBinding],
        owner: str | None = None,
        download: Callable[..., DownloadedSource] = stream_download,
        lease_factory: Callable[..., VisibilityLease] = VisibilityLease,
        reconciler: SourceReconciler | None = None,
        monotonic: Callable[[], float] | None = None,
        clock_ms: Callable[[], int] | None = None,
        cleanup_verifier: CanonicalCleanupVerifier | None = None,
    ) -> None:
        self.config = config
        self.worker_config = worker_config
        self.source_config = source_config
        self.queue = queue_client
        self.live_queue = live_queue_client
        self.finalizer = finalizer
        self.ledger = ledger
        self.recovery = recovery
        self.sources = dict(sources)
        self.owner = owner or (
            f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:12]}"
        )
        self._download = download
        self._lease_factory = lease_factory
        self._monotonic = monotonic or time.monotonic
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.cleanup_verifier = cleanup_verifier
        self.reconciler: SourceReconciler | None = None
        self._next_reconcile_at = self._monotonic()

        if config.mode is not FinalizerMode.DISABLED:
            if not config.source_allowlist:
                raise RuntimeConfigurationError(
                    "a non-disabled worker requires a source allowlist"
                )
            if not worker_config.reconcile_enabled:
                raise RuntimeConfigurationError(
                    "a non-disabled worker requires version-aware source "
                    "reconciliation; Event Grid is additive only"
                )
            if config.delete_landing_enabled and cleanup_verifier is None:
                raise RuntimeConfigurationError(
                    "landing deletion requires a canonical cleanup verifier"
                )
            missing = set(config.source_allowlist) - set(self.sources)
            if missing:
                raise RuntimeConfigurationError(
                    "allowlisted sources have no configured client: "
                    + ", ".join(sorted(missing))
                )
            self.reconciler = reconciler or SourceReconciler(
                sources=self.sources,
                source_allowlist=config.source_allowlist,
                queue_client=self.queue,
                ledger=self.ledger,
                mode=config.mode,
                owner=self.owner,
                list_page_size=worker_config.reconcile_list_page_size,
                max_blobs_per_pass=(
                    worker_config.reconcile_max_blobs_per_pass
                ),
                max_jobs_per_pass=worker_config.reconcile_max_jobs_per_pass,
                claim_ttl_ms=(
                    worker_config.reconcile_claim_ttl_seconds * 1000
                ),
                retry_after_ms=(
                    worker_config.reconcile_retry_after_seconds * 1000
                ),
                delete_landing_enabled=config.delete_landing_enabled,
                delete_source_allowlist=config.delete_source_allowlist,
            )

    def _binding(self, job: QueueJob) -> SourceBinding:
        if job.source_alias not in self.config.source_allowlist:
            raise SourceNotAllowed(
                f"queue source alias is not allowlisted: {job.source_alias}"
            )
        binding = self.sources.get(job.source_alias)
        if binding is None or not binding.route.accepts(job):
            raise SourceNotAllowed(
                "queue source identity does not match its trusted alias"
            )
        return binding

    def _source_key(self, source: DownloadedSource) -> str:
        return self._source_ref_key(source.ref)

    def _source_ref_key(self, source_ref: Any) -> str:
        generation = source_ref.generation
        if self.config.mode is FinalizerMode.SHADOW:
            generation += "|shadow"
        return canonical_source_key(
            source_ref.account,
            source_ref.container,
            source_ref.name,
            generation,
        )

    @staticmethod
    def _summary_matches_job(summary: Mapping[str, Any], job: QueueJob) -> bool:
        return (
            summary.get("account") == job.account
            and summary.get("container") == job.container
            and summary.get("blob_name") == job.name
            and summary.get("immutable_version") == job.source.generation
            and summary.get("source_size_bytes") == job.size_bytes
        )

    def _ack_terminal_retry(
        self, job: QueueJob, visibility: VisibilityLease
    ) -> WorkerOutcome | None:
        """ACK a proven terminal redelivery without needing the landing bytes.

        This closes the unavoidable crash window after a generation-fenced
        landing delete and before queue deletion. The immutable job identity is
        compared with the ledger before any callback can authorize the ACK.
        """

        source_key = self._source_ref_key(job.source)
        try:
            summary = self.ledger.require(source_key)
        except LedgerError:
            return None
        if not self._summary_matches_job(summary, job):
            log.error("ledger identity disagrees with queue job; refusing ACK")
            return WorkerOutcome.RETRY
        state = summary.get("state")
        if state == "quarantined" and summary.get("quarantine_verified") is True:
            visibility.ack_when_safe(
                ledger_ack_allowed=lambda: False,
                quarantine_verified=lambda: self.ledger.ack_allowed(source_key),
            )
            return WorkerOutcome.QUARANTINED
        if self.config.mode is FinalizerMode.SHADOW and state == "complete":
            visibility.ack_when_safe(
                ledger_ack_allowed=lambda: (
                    self.ledger.require(source_key).get("state") == "complete"
                )
            )
            return WorkerOutcome.ACKED
        if self.config.mode is FinalizerMode.ACTIVE and state in {
            "raw_archived",
            "raw_deleted",
        }:
            if (
                state == "raw_archived"
                and self.config.source_cleanup_allowed(source_key)
                and summary.get("cleanup_status") != "ineligible"
            ):
                # Selected archived sources must pass through the live cleanup
                # verifier; the old terminal fast path stranded the backlog.
                return None
            visibility.ack_when_safe(
                ledger_ack_allowed=lambda: self.ledger.ack_allowed(source_key)
            )
            return WorkerOutcome.ACKED
        return None

    def _normal_ack_allowed(
        self, result: FinalizationResult, source_key: str
    ) -> bool:
        summary = self.ledger.require(source_key)
        if result.authoritative:
            return bool(result.queue_ack_allowed) and self.ledger.ack_allowed(
                source_key
            )
        return (
            bool(result.queue_ack_allowed)
            and summary.get("state") == "complete"
        )

    def _completion_allowed(
        self,
        source_key: str,
        *,
        cleanup_proof_id: str,
        delete_hold_proof_id: str,
    ) -> bool:
        summary = self.ledger.require(source_key)
        return (
            summary.get("state") == "raw_archived"
            and summary.get("recovery_verified") is True
            and summary.get("cleanup_status") == "verified"
            and summary.get("cleanup_verified") is True
            and summary.get("delete_hold_verified") is True
            and summary.get("cleanup_proof_id") == cleanup_proof_id
            and summary.get("delete_hold_proof_id") == delete_hold_proof_id
            and self.ledger.ack_allowed(source_key)
        )

    def _cleanup_ineligible_reason(self, source_key: str) -> str:
        summary = self.ledger.require(source_key)
        if (
            summary.get("soh_disposition") != "written"
            or not summary.get("soh_history_record_ids")
        ):
            return "source ledger has no nonempty written SOH proof"
        reconciliation = self.ledger.reconciliation(source_key)
        if any(
            hour.get("disposition") == "policy_omitted"
            for hour in reconciliation.get("hours") or []
        ):
            return "one or more source hours were policy_omitted"
        return ""

    def _record_cleanup_ineligible(
        self, source_key: str, blob_name: str, reason: str
    ) -> None:
        lease = self.ledger.acquire(
            source_key, self.owner, self.config.worker_lease_ms
        )
        self.ledger.record_cleanup_ineligible(lease, reason=reason)
        log.warning(
            "landing retained because cleanup proof is ineligible: %s (%s)",
            blob_name,
            reason,
        )

    @staticmethod
    def _recovery_proof(document: Mapping[str, Any], purpose: str) -> RecoveryProof:
        return RecoveryProof(
            container=str(document.get("container") or ""),
            blob=str(document.get("blob") or ""),
            etag=str(document.get("etag") or ""),
            sha256=str(document.get("sha256") or ""),
            bytes_verified=int(document.get("bytes_verified") or 0),
            purpose=purpose,
        )

    def _delete_landing_if_enabled(
        self,
        result: FinalizationResult,
        source: DownloadedSource,
        landing_container: Any,
    ) -> None:
        if not self.config.delete_landing_enabled:
            return
        if not result.authoritative or result.state != "raw_archived":
            return
        if not self.config.source_cleanup_allowed(
            result.source_key, source.ref.name
        ):
            return
        if self.cleanup_verifier is None:  # Constructor validates this invariant.
            raise RuntimeConfigurationError("canonical cleanup verifier is missing")

        ineligible = self._cleanup_ineligible_reason(result.source_key)
        if ineligible:
            self._record_cleanup_ineligible(
                result.source_key,
                source.ref.name,
                ineligible,
            )
            return

        # Finish the large restricted-copy work before taking the delete-time
        # canonical snapshot. A retry resumed from raw_archived does not carry
        # a process-local recovery proof; content-addressed preserve performs a
        # complete destination re-read and reconstructs it. An abandoned fresh
        # hold simply expires under its dedicated lifecycle rule.
        proof = result.recovery_proof or self.recovery.preserve(source)
        delete_hold = self.recovery.preserve_delete_hold(source)

        try:
            canonical = self.cleanup_verifier.verify(source, result.source_key)
        except CanonicalCleanupPermanentlyIneligible as exc:
            self._record_cleanup_ineligible(
                result.source_key,
                source.ref.name,
                str(exc),
            )
            return
        current_hours = []
        for hour in canonical.hours:
            current_hours.append({
                "identity": f"{hour.device_id}/{hour.hour_key}",
                "device_id": hour.device_id,
                "origin": hour.origin,
                "hour_key": hour.hour_key,
                "manifest_path": hour.manifest_path,
                "catalog_id_path": hour.catalog_id_path,
                "transaction_id": hour.transaction_id,
                "audio_sha256": hour.audio_sha256,
                "manifest_sha256": hour.manifest_sha256,
                "archive_pcm_sha256": hour.archive_pcm_sha256,
                "catalog_etag": hour.catalog_etag,
                "catalog_document_sha256": hour.catalog_document_sha256,
                "soh_record_count": hour.soh_record_count,
                "retained_intervals": hour.retained_intervals,
                "retained_samples": hour.retained_samples,
                "retained_identities_sha256": (
                    hour.retained_identities_sha256
                ),
                "voice_omitted_intervals": hour.voice_omitted_intervals,
                "voice_omitted_samples": hour.voice_omitted_samples,
                "voice_omitted_identities_sha256": (
                    hour.voice_omitted_identities_sha256
                ),
            })
        lease = self.ledger.acquire(
            result.source_key, self.owner, self.config.worker_lease_ms
        )
        cleanup_summary = self.ledger.record_cleanup_verification(
            lease,
            proof_sha256=canonical.evidence_sha256,
            coverage_sha256=canonical.coverage_sha256,
            source_intervals=canonical.source_intervals,
            retained_intervals=canonical.retained_intervals,
            retained_samples=sum(hour.retained_samples for hour in canonical.hours),
            current_hours=current_hours,
            soh_record_ids=canonical.soh_record_ids,
            soh_documents_sha256=canonical.soh_documents_sha256,
        )
        cleanup_proof_id = str(cleanup_summary.get("cleanup_proof_id") or "")
        if not cleanup_proof_id:
            raise RuntimeConfigurationError(
                "cleanup verification returned no durable proof pointer"
            )
        lease = self.ledger.acquire(
            result.source_key, self.owner, self.config.worker_lease_ms
        )
        hold_summary = self.ledger.record_delete_hold(
            lease,
            container=delete_hold.container,
            blob=delete_hold.blob,
            etag=delete_hold.etag,
            sha256=delete_hold.sha256,
            bytes_verified=delete_hold.bytes_verified,
        )
        delete_hold_proof_id = str(
            hold_summary.get("delete_hold_proof_id") or ""
        )
        if not delete_hold_proof_id:
            raise RuntimeConfigurationError(
                "delete-hold verification returned no durable proof pointer"
            )

        def completion_allowed() -> bool:
            if not self._completion_allowed(
                result.source_key,
                cleanup_proof_id=cleanup_proof_id,
                delete_hold_proof_id=delete_hold_proof_id,
            ):
                return False
            return self.cleanup_verifier.refence(canonical)

        deletion = self.recovery.delete_landing(
            landing_container,
            source.ref,
            source_sha256=source.sha256,
            source_size_bytes=source.size_bytes,
            recovery_proof=proof,
            delete_hold_proof=delete_hold,
            completion_allowed=completion_allowed,
        )
        if deletion.deleted or deletion.already_absent:
            lease = self.ledger.acquire(
                result.source_key, self.owner, self.config.worker_lease_ms
            )
            self.ledger.record_source_deleted(
                lease,
                deleted=deletion.deleted,
                already_absent=deletion.already_absent,
            )
        elif deletion.generation_changed:
            log.warning(
                "landing name now points at a different generation; preserved it: %s",
                source.ref.name,
            )

    @staticmethod
    def _quarantine_reason(exc: BaseException) -> str:
        text = " ".join(str(exc).split())
        return f"{type(exc).__name__}: {text}"[:1024]

    def _resume_absent_cleanup(
        self,
        job: QueueJob,
        landing_container: Any,
        visibility: VisibilityLease,
        exc: BaseException,
    ) -> bool:
        """Close the delete-before-receipt crash window after a 404 download."""

        if _status_code(exc) != 404:
            return False
        source_key = self._source_ref_key(job.source)
        try:
            summary = self.ledger.require(source_key)
            if (
                not self.config.source_cleanup_allowed(source_key)
                or summary.get("state") != "raw_archived"
                or summary.get("cleanup_verified") is not True
                or summary.get("delete_hold_verified") is not True
            ):
                return False
            recovery_document = self.ledger.current_recovery(source_key)
            cleanup_document = self.ledger.current_cleanup(source_key)
            hold_document = self.ledger.current_delete_hold(source_key)
            if (
                recovery_document is None
                or cleanup_document is None
                or hold_document is None
                or self.cleanup_verifier is None
            ):
                return False
            # The three reads above are not one Cosmos transaction. Derive the
            # IDs from the child documents actually re-fenced/reverified, then
            # require the final summary snapshot to point at exactly those
            # children. A stale initial summary must never authorize different
            # proof bytes after a concurrent cleanup attempt advances pointers.
            cleanup_proof_id = str(cleanup_document.get("id") or "")
            delete_hold_proof_id = str(hold_document.get("id") or "")
            if not cleanup_proof_id or not delete_hold_proof_id:
                return False

            def completion_allowed() -> bool:
                if not self._completion_allowed(
                    source_key,
                    cleanup_proof_id=cleanup_proof_id,
                    delete_hold_proof_id=delete_hold_proof_id,
                ):
                    return False
                return self.cleanup_verifier.refence(cleanup_document)

            result = self.recovery.delete_landing(
                landing_container,
                job.source,
                source_sha256=str(summary.get("source_sha256") or ""),
                source_size_bytes=(
                    int(summary["source_size_bytes"])
                    if summary.get("source_size_bytes") is not None
                    else -1
                ),
                recovery_proof=self._recovery_proof(
                    recovery_document, "recovery"
                ),
                delete_hold_proof=self._recovery_proof(
                    hold_document, "delete_hold"
                ),
                completion_allowed=completion_allowed,
            )
            if not (result.deleted or result.already_absent):
                return False
            lease = self.ledger.acquire(
                source_key, self.owner, self.config.worker_lease_ms
            )
            self.ledger.record_source_deleted(
                lease,
                deleted=result.deleted,
                already_absent=result.already_absent,
            )
            visibility.ack_when_safe(
                ledger_ack_allowed=lambda: (
                    self.ledger.require(source_key).get("state") == "raw_deleted"
                )
            )
            log.info(
                "completed deletion receipt after landing generation was absent: %s",
                job.name,
            )
            return True
        except Exception:
            log.exception(
                "absent landing cleanup could not prove its deletion receipt: %s",
                job.name,
            )
            return False

    def _quarantine_and_ack(
        self,
        source: DownloadedSource,
        exc: BaseException,
        visibility: VisibilityLease,
    ) -> None:
        source_key = self._source_key(source)
        self.ledger.receive(
            source_key=source_key,
            account=source.ref.account,
            container=source.ref.container,
            blob_name=source.ref.name,
            immutable_version=source.ref.generation,
            source_sha256=source.sha256,
            source_size_bytes=source.size_bytes,
        )
        proof = self.recovery.quarantine(source)
        lease = self.ledger.acquire(
            source_key, self.owner, self.config.worker_lease_ms
        )
        reason = self._quarantine_reason(exc)
        self.ledger.record_verified_quarantine(
            lease,
            reason=reason,
            container=proof.container,
            blob=proof.blob,
            etag=proof.etag,
            sha256=proof.sha256,
            bytes_verified=proof.bytes_verified,
        )

        def verified() -> bool:
            summary = self.ledger.require(source_key)
            return (
                summary.get("state") == "quarantined"
                and summary.get("quarantine_verified") is True
                and summary.get("source_sha256") == proof.sha256
                and summary.get("quarantine_blob") == proof.blob
                and self.ledger.ack_allowed(source_key)
            )

        visibility.ack_when_safe(
            ledger_ack_allowed=lambda: False,
            quarantine_verified=verified,
        )

    def _process_owned_message(
        self, message: Any, visibility: VisibilityLease
    ) -> WorkerOutcome:
        try:
            job = parse_worker_job(message.content, self.sources)
            binding = self._binding(job)
        except (QueueJobError, SourceNotAllowed) as exc:
            # No trusted source means no bytes can be checksum-retained. The
            # poison ACK gate intentionally cannot be satisfied.
            log.error("unacknowledged invalid finalizer job: %s", exc)
            return WorkerOutcome.RETRY

        try:
            terminal = self._ack_terminal_retry(job, visibility)
        except Exception:
            log.exception("terminal ledger check failed; message remains for retry")
            return WorkerOutcome.RETRY
        if terminal is not None:
            return terminal

        try:
            source = self._download(
                binding.container_client, job.source, self.source_config
            )
        except (SourceChangedError, SourceTooLargeError, SourceError) as exc:
            log.warning(
                "source download left for retry (%s/%s): %s",
                job.source_alias,
                job.name,
                exc,
            )
            return WorkerOutcome.RETRY
        except Exception as exc:
            if self._resume_absent_cleanup(
                job, binding.container_client, visibility, exc
            ):
                return WorkerOutcome.ACKED
            log.exception(
                "transient source download failure (%s/%s)",
                job.source_alias,
                job.name,
            )
            return WorkerOutcome.RETRY

        with source:
            if source.size_bytes != job.size_bytes:
                log.error(
                    "queued source size does not match generation (%s/%s): %d != %d",
                    job.source_alias,
                    job.name,
                    job.size_bytes,
                    source.size_bytes,
                )
                return WorkerOutcome.RETRY
            try:
                process_kwargs = (
                    {"allow_live": False} if job.archive_only else {}
                )
                result = self.finalizer.process(
                    source,
                    owner=self.owner,
                    source_alias=job.source_alias,
                    **process_kwargs,
                )
                visibility.raise_if_failed()
                self._delete_landing_if_enabled(
                    result, source, binding.container_client
                )
                visibility.raise_if_failed()
                visibility.ack_when_safe(
                    ledger_ack_allowed=lambda: self._normal_ack_allowed(
                        result, result.source_key
                    )
                )
                return WorkerOutcome.ACKED
            except _PERMANENT_SOURCE_ERRORS as exc:
                try:
                    self._quarantine_and_ack(source, exc, visibility)
                except Exception:
                    log.exception(
                        "verified quarantine failed; source remains unacknowledged "
                        "(%s/%s)",
                        job.source_alias,
                        job.name,
                    )
                    return WorkerOutcome.RETRY
                return WorkerOutcome.QUARANTINED
            except Exception:
                dequeue_count = int(getattr(message, "dequeue_count", 0) or 0)
                if dequeue_count >= self.worker_config.max_dequeue:
                    log.exception(
                        "job exceeded dequeue threshold but remains durable and "
                        "unacknowledged (%s/%s, attempts=%d)",
                        job.source_alias,
                        job.name,
                        dequeue_count,
                    )
                else:
                    log.exception(
                        "transient finalization failure (%s/%s)",
                        job.source_alias,
                        job.name,
                    )
                return WorkerOutcome.RETRY

    def run_once(self) -> WorkerOutcome:
        """Poll and process at most one job; disabled mode performs no I/O."""

        if self.config.mode is FinalizerMode.DISABLED:
            return WorkerOutcome.DISABLED

        # The change-feed lane carries fresh detection work. Poll it before
        # running reconciliation because a retained-container listing can take
        # seconds at fleet scale. A live-queue outage fails closed instead of
        # silently spending capacity on historical work while fresh jobs wait.
        if self.live_queue is not None:
            live = self._receive_one(self.live_queue, "live")
            if live is _QUEUE_RECEIVE_FAILED:
                return WorkerOutcome.RETRY
            if live is not None:
                return self._process_queue_message(
                    self.live_queue, live, live_lane=True
                )

        reconcile_failed = self._reconcile_if_due()
        message = self._receive_one(self.queue, "reconciliation")
        if message is _QUEUE_RECEIVE_FAILED:
            return WorkerOutcome.RETRY
        if message is None:
            return WorkerOutcome.RETRY if reconcile_failed else WorkerOutcome.IDLE
        return self._process_queue_message(self.queue, message)

    def _receive_one(self, queue: Any, lane: str) -> Any:
        try:
            messages = queue.receive_messages(
                messages_per_page=1,
                visibility_timeout=self.worker_config.queue_visibility_seconds,
            )
            return next(iter(messages), None)
        except Exception:
            log.exception("%s queue receive failed", lane)
            return _QUEUE_RECEIVE_FAILED

    def _handoff_expired_live(
        self, message: Any, visibility: VisibilityLease
    ) -> WorkerOutcome | None:
        """Move an expired priority job to archival work without losing it.

        Government Change Feed ``uploaded_ms`` is the priority-lane clock.  It
        is observed after capture for this source contract; capture-time policy
        remains authoritative inside the finalizer for every non-expired job.
        Unknown, boundary-age, and future upload timestamps stay on the normal
        path.  This method is called only for the dedicated live queue.
        """

        if not self.config.live_demotion_enabled:
            return None
        try:
            job = parse_worker_job(message.content, self.sources)
            self._binding(job)
        except (QueueJobError, SourceNotAllowed):
            return None
        if job.uploaded_ms <= 0:
            return None
        if self._clock_ms() <= job.uploaded_ms + self.config.live_window_ms:
            return None

        visibility.handoff_and_ack(
            lambda: self.queue.send_message(job.to_json())
        )
        log.debug(
            "expired live job handed off to archival queue (%s/%s)",
            job.source_alias,
            job.name,
        )
        return WorkerOutcome.HANDED_OFF

    def _process_queue_message(
        self, queue: Any, message: Any, *, live_lane: bool = False
    ) -> WorkerOutcome:
        try:
            with self._lease_factory(
                queue,
                message,
                visibility_timeout_s=self.worker_config.queue_visibility_seconds,
                renew_interval_s=self.worker_config.queue_renew_seconds,
            ) as visibility:
                if live_lane:
                    handed_off = self._handoff_expired_live(message, visibility)
                    if handed_off is not None:
                        return handed_off
                return self._process_owned_message(message, visibility)
        except Exception:
            log.exception("queue ownership/ack failure; message remains for retry")
            return WorkerOutcome.RETRY

    def _reconcile_if_due(self) -> bool:
        """Run one bounded source pass; return whether the attempt failed."""
        if self.reconciler is None:
            return False
        now = self._monotonic()
        if now < self._next_reconcile_at:
            return False
        # Rate-limit failures as well as successes. A listing/RBAC outage must
        # not become a hot loop that starves already-durable queue work.
        self._next_reconcile_at = (
            now + self.worker_config.reconcile_interval_seconds
        )
        try:
            result = self.reconciler.scan_once()
        except Exception:
            log.exception("bounded source reconciliation failed")
            return True
        log.info(
            "source reconciliation scanned=%d enqueued=%d terminal=%d "
            "suppressed=%d non_zip=%d aliases=%d",
            result.blobs_scanned,
            result.jobs_enqueued,
            result.terminal_skipped,
            result.retry_suppressed,
            result.non_zip_skipped,
            result.aliases_scanned,
        )
        return False

    def run_forever(
        self,
        *,
        stop: threading.Event | None = None,
        idle_seconds: float = 2.0,
    ) -> None:
        if self.config.mode is FinalizerMode.DISABLED:
            log.info("Blob Finalizer disabled; queue will not be consumed")
            return
        stop = stop or threading.Event()
        while not stop.is_set():
            outcome = self.run_once()
            if outcome in {WorkerOutcome.IDLE, WorkerOutcome.RETRY}:
                stop.wait(max(0.1, idle_seconds))


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeConfigurationError(f"{name} is required")
    return value


def _json_object(name: str, default: str = "{}") -> dict[str, Any]:
    raw = os.environ.get(name, default)
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeConfigurationError(f"{name} must be a JSON object") from exc
    if not isinstance(value, dict):
        raise RuntimeConfigurationError(f"{name} must be a JSON object")
    return value


def _json_array(name: str, default: str = "[]") -> list[Any]:
    raw = os.environ.get(name, default)
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeConfigurationError(f"{name} must be a JSON array") from exc
    if not isinstance(value, list):
        raise RuntimeConfigurationError(f"{name} must be a JSON array")
    return value


def _account_key_connection_string(
    name: str, value: Any, *, expected_account: str = ""
) -> str:
    """Validate a shared-key Storage connection string without exposing it.

    The SDK also accepts SAS connection strings.  Account-key mode must not
    silently broaden into that credential type, so both ``AccountName`` and
    ``AccountKey`` are required and SAS/development-storage shortcuts are
    rejected before any client is constructed.
    """

    message = f"{name} must be an Azure Storage account-key connection string"
    if not isinstance(value, str) or not value.strip():
        raise RuntimeConfigurationError(message)

    result = value.strip()
    components: dict[str, str] = {}
    for raw_component in result.split(";"):
        raw_component = raw_component.strip()
        if not raw_component:
            continue
        key, separator, component_value = raw_component.partition("=")
        normalized_key = key.strip().lower()
        if (
            not separator
            or not normalized_key
            or not component_value.strip()
            or normalized_key in components
        ):
            raise RuntimeConfigurationError(message)
        components[normalized_key] = component_value.strip()

    if (
        not components.get("accountname")
        or not components.get("accountkey")
        or "sharedaccesssignature" in components
        or "usedevelopmentstorage" in components
    ):
        raise RuntimeConfigurationError(message)
    if (
        expected_account
        and components["accountname"].lower() != expected_account.lower()
    ):
        raise RuntimeConfigurationError(
            f"{name} AccountName does not match its configured source account"
        )

    for endpoint in ("blobendpoint", "queueendpoint"):
        endpoint_value = components.get(endpoint)
        if endpoint_value:
            _service_url(f"{name} {endpoint}", endpoint_value)
    return result


def _storage_auth(config: FinalizerConfig) -> _StorageAuth:
    """Load one explicit Blob/Queue auth mode before client creation."""

    mode_name = "FINALIZER_STORAGE_AUTH_MODE"
    mode = os.environ.get(mode_name, "").strip().lower()
    if mode not in {"account_key", "managed_identity"}:
        raise RuntimeConfigurationError(
            f"{mode_name} must be account_key or managed_identity for an "
            "enabled worker"
        )

    aliases = set(config.source_allowlist)
    if not aliases:
        raise RuntimeConfigurationError(
            "enabled storage authentication requires a non-empty source allowlist"
        )
    raw_sources = _json_object("FINALIZER_SOURCE_CONNECTION_STRINGS_JSON")
    if mode == "managed_identity":
        forbidden = [
            name
            for name in (
                "FINALIZER_QUEUE_CONNECTION_STRING",
                "FINALIZER_RECOVERY_CONNECTION_STRING",
                "ARCHIVER_BLOB_CONNECTION_STRING",
            )
            if os.environ.get(name, "").strip()
        ]
        if raw_sources:
            forbidden.append("FINALIZER_SOURCE_CONNECTION_STRINGS_JSON")
        if forbidden:
            raise RuntimeConfigurationError(
                "managed_identity storage mode forbids account-key settings: "
                + ", ".join(sorted(forbidden))
            )
        return _StorageAuth(
            mode=mode,
            queue_account_url=_service_url(
                "FINALIZER_QUEUE_ACCOUNT_URL",
                _required_env("FINALIZER_QUEUE_ACCOUNT_URL"),
            ),
            recovery_account_url=_service_url(
                "FINALIZER_RECOVERY_ACCOUNT_URL",
                _required_env("FINALIZER_RECOVERY_ACCOUNT_URL"),
            ),
            archive_account_url=_service_url(
                "ARCHIVER_BLOB_ACCOUNT_URL",
                _required_env("ARCHIVER_BLOB_ACCOUNT_URL"),
            ),
        )

    missing = aliases - set(raw_sources)
    unknown = set(raw_sources) - aliases
    if missing:
        raise RuntimeConfigurationError(
            "source connection strings are missing allowlisted aliases: "
            + ", ".join(sorted(missing))
        )
    if unknown:
        raise RuntimeConfigurationError(
            "source connection strings name non-allowlisted aliases: "
            + ", ".join(sorted(unknown))
        )
    source_connections = {
        alias: _account_key_connection_string(
            f"FINALIZER_SOURCE_CONNECTION_STRINGS_JSON[{alias}]",
            raw_sources[alias],
        )
        for alias in sorted(aliases)
    }

    return _StorageAuth(
        mode=mode,
        queue_connection_string=_account_key_connection_string(
            "FINALIZER_QUEUE_CONNECTION_STRING",
            os.environ.get("FINALIZER_QUEUE_CONNECTION_STRING", ""),
        ),
        source_connection_strings=MappingProxyType(source_connections),
        recovery_connection_string=_account_key_connection_string(
            "FINALIZER_RECOVERY_CONNECTION_STRING",
            os.environ.get("FINALIZER_RECOVERY_CONNECTION_STRING", ""),
        ),
        archive_connection_string=_account_key_connection_string(
            "ARCHIVER_BLOB_CONNECTION_STRING",
            os.environ.get("ARCHIVER_BLOB_CONNECTION_STRING", ""),
        ),
    )


def _consumer_headroom_rules() -> tuple[ConsumerGroupHeadroomRule, ...]:
    """Parse the explicit active-mode consumer topology.

    There is intentionally no permissive default.  Stream length is not a
    backlog metric and topology drift must not silently bypass detector, voice,
    candidate, or validator pressure.  ``RedisHeadroom`` also fails closed if a
    live route has no matching ``admission_stream`` rule.
    """

    name = "FINALIZER_REDIS_HEADROOM_RULES_JSON"
    values = _json_array(name)
    if not values:
        raise RuntimeConfigurationError(
            f"{name} must contain at least one active consumer-group rule"
        )
    required = {
        "admission_stream",
        "stream",
        "group",
        "max_pending",
        "max_lag_ms",
    }
    rules: list[ConsumerGroupHeadroomRule] = []
    for index, raw in enumerate(values):
        if not isinstance(raw, Mapping) or set(raw) != required:
            raise RuntimeConfigurationError(
                f"{name}[{index}] must contain exactly: "
                + ", ".join(sorted(required))
            )
        try:
            rule = ConsumerGroupHeadroomRule(
                admission_stream=raw["admission_stream"],
                stream=raw["stream"],
                group=raw["group"],
                max_pending=raw["max_pending"],
                max_lag_ms=raw["max_lag_ms"],
            )
        except (TypeError, ValueError) as exc:
            raise RuntimeConfigurationError(
                f"{name}[{index}] is invalid: {exc}"
            ) from exc
        rules.append(rule)
    try:
        # Validate duplicate identities before any Redis connection is used.
        RedisHeadroom(None, rules)
    except (TypeError, ValueError) as exc:
        raise RuntimeConfigurationError(f"{name} is invalid: {exc}") from exc
    return tuple(rules)


def _service_url(name: str, value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise RuntimeConfigurationError(
            f"{name} must be a credential-free HTTP service URL"
        )
    if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise RuntimeConfigurationError(f"non-local {name} must use HTTPS")
    return value


def _identity_credential():
    """Build the credential used by Cosmos and explicit identity Storage mode."""

    from azure.identity import DefaultAzureCredential

    client_id = os.environ.get("AZURE_CLIENT_ID", "").strip()
    kwargs = {"managed_identity_client_id": client_id} if client_id else {}
    return DefaultAzureCredential(**kwargs)


def _queue_client(
    storage: _StorageAuth,
    credential: Any,
    *,
    queue_name: str | None = None,
):
    from azure.storage.queue import QueueClient

    queue_name = queue_name or _required_env("FINALIZER_QUEUE_NAME")
    if storage.mode == "account_key":
        return QueueClient.from_connection_string(
            storage.queue_connection_string, queue_name=queue_name
        )
    if credential is None:
        raise RuntimeConfigurationError(
            "managed_identity storage mode requires an identity credential"
        )
    return QueueClient(
        account_url=storage.queue_account_url,
        queue_name=queue_name,
        credential=credential,
    )


def _blob_service(
    storage: _StorageAuth,
    *,
    connection_string: str = "",
    account_url: str = "",
    credential: Any,
):
    from azure.storage.blob import BlobServiceClient

    if storage.mode == "account_key":
        return BlobServiceClient.from_connection_string(connection_string)
    if credential is None:
        raise RuntimeConfigurationError(
            "managed_identity storage mode requires an identity credential"
        )
    return BlobServiceClient(account_url=account_url, credential=credential)


def _source_bindings(
    config: FinalizerConfig, storage: _StorageAuth, credential: Any
) -> dict[str, SourceBinding]:
    values = _json_object("FINALIZER_SOURCE_CONFIG_JSON")

    bindings: dict[str, SourceBinding] = {}
    for alias in config.source_allowlist:
        raw = values.get(alias)
        if not isinstance(raw, Mapping):
            raise RuntimeConfigurationError(
                f"FINALIZER_SOURCE_CONFIG_JSON has no object for {alias}"
            )
        route = SourceRoute(
            alias=alias,
            account=str(raw.get("account_name") or ""),
            container=str(raw.get("container") or ""),
            account_url=str(raw.get("account_url") or ""),
            generation_protection=str(
                raw.get("generation_protection") or "unverified"
            ),
        )
        connection_string = storage.source_connection_strings.get(alias, "")
        if connection_string:
            connection_string = _account_key_connection_string(
                f"FINALIZER_SOURCE_CONNECTION_STRINGS_JSON[{alias}]",
                connection_string,
                expected_account=route.account,
            )
        service = _blob_service(
            storage,
            connection_string=connection_string,
            account_url=route.account_url,
            credential=credential,
        )
        bindings[alias] = SourceBinding(
            route=route,
            container_client=service.get_container_client(route.container),
        )
    return bindings


def _cosmos(credential: Any):
    from azure.cosmos import CosmosClient

    connection_string = os.environ.get(
        "FINALIZER_COSMOS_CONNECTION_STRING", ""
    ).strip()
    if connection_string:
        client = CosmosClient.from_connection_string(connection_string)
    else:
        client = CosmosClient(
            _required_env("FINALIZER_COSMOS_ENDPOINT"), credential=credential
        )
    database = client.get_database_client(
        _required_env("FINALIZER_COSMOS_DATABASE")
    )
    return client, database


def _recovery_store(
    storage: _StorageAuth,
    credential: Any,
    *,
    delete_landing_enabled: bool = False,
) -> RecoveryStore:
    service = _blob_service(
        storage,
        connection_string=storage.recovery_connection_string,
        account_url=storage.recovery_account_url,
        credential=credential,
    )
    recovery_name = _required_env("FINALIZER_RECOVERY_CONTAINER")
    quarantine_name = _required_env("FINALIZER_QUARANTINE_CONTAINER")
    delete_hold_name = os.environ.get(
        "FINALIZER_DELETE_HOLD_CONTAINER", ""
    ).strip()
    if delete_landing_enabled and not delete_hold_name:
        raise RuntimeConfigurationError(
            "FINALIZER_DELETE_HOLD_CONTAINER is required for landing deletion"
        )
    if delete_landing_enabled and delete_hold_name in {
        recovery_name,
        quarantine_name,
    }:
        raise RuntimeConfigurationError(
            "the delete-hold container must be distinct from recovery and quarantine"
        )
    return RecoveryStore(
        service.get_container_client(recovery_name),
        recovery_container_name=recovery_name,
        quarantine_container=service.get_container_client(quarantine_name),
        quarantine_container_name=quarantine_name,
        delete_hold_container=(
            service.get_container_client(delete_hold_name)
            if delete_hold_name
            else None
        ),
        delete_hold_container_name=delete_hold_name,
    )


def _publisher(
    mode: FinalizerMode,
    source_config: SourceConfig,
    storage: _StorageAuth,
) -> tuple[ArchivePublisher, AudioCatalog]:
    config = ArchiverConfig()
    # Override both fields from the validated mode. There is no environment-
    # driven credential precedence left for BlobStore to resolve.
    if storage.mode == "account_key":
        config.blob.connection_string = storage.archive_connection_string
        config.blob.account_url = ""
    else:
        config.blob.connection_string = ""
        config.blob.account_url = storage.archive_account_url
    soh_container = os.environ.get("FINALIZER_SOH_CONTAINER", "").strip()
    if soh_container:
        config.catalog.soh_history_container = soh_container

    blob = BlobStore(config)
    blob.connect()
    catalog = AudioCatalog(config)
    catalog.connect()
    publisher = ArchivePublisher(
        config,
        blob,
        catalog,
        require_catalog=mode is FinalizerMode.ACTIVE,
        require_soh=mode is FinalizerMode.ACTIVE,
        # Shadow needs read-only production catalog access to reproduce the
        # historical hourly/15-minute layout, but it must never mutate that
        # catalog or enroll devices. Its Blob target remains the isolated
        # shadow container selected by Terraform.
        publish_catalog=mode is FinalizerMode.ACTIVE,
        embed_soh=mode is FinalizerMode.ACTIVE,
        max_archive_pcm_bytes=source_config.max_archive_pcm_bytes,
    )
    return publisher, catalog


def _redis_runtime(config: FinalizerConfig):
    import redis

    client = redis.Redis.from_url(
        _required_env("FINALIZER_REDIS_URL"), decode_responses=False
    )
    headroom = RedisHeadroom(client, _consumer_headroom_rules())
    admission = LiveAdmissionController(
        client,
        live_window_ms=config.live_window_ms,
        max_future_skew_ms=config.max_future_skew_ms,
        rate_per_second=config.redis_rate_per_second,
        token_capacity=float(max(1, config.redis_batch_size)),
        max_inflight=config.redis_max_inflight,
        batch_size=config.redis_batch_size,
        headroom=headroom,
        max_wait_ms=int(os.environ.get("FINALIZER_REDIS_MAX_WAIT_MS", "30000")),
    )
    return admission, RedisLatestState(client)


def build_worker_from_env():
    """Construct production clients without performing any queue mutation."""

    config = FinalizerConfig.from_env()
    worker_config = WorkerConfig.from_env()
    source_config = SourceConfig.from_env()
    if config.mode is FinalizerMode.DISABLED:
        return _DisabledWorker(config, worker_config, source_config)

    storage = _storage_auth(config)
    credential = _identity_credential()
    storage_credential = (
        credential if storage.mode == "managed_identity" else None
    )
    backlog_queue_name = _required_env("FINALIZER_QUEUE_NAME")
    queue = _queue_client(
        storage, storage_credential, queue_name=backlog_queue_name
    )
    live_queue_name = os.environ.get("FINALIZER_LIVE_QUEUE_NAME", "").strip()
    if config.live_demotion_enabled and (
        not live_queue_name or live_queue_name == backlog_queue_name
    ):
        raise RuntimeConfigurationError(
            "live demotion requires a distinct FINALIZER_LIVE_QUEUE_NAME"
        )
    live_queue = (
        _queue_client(
            storage,
            storage_credential,
            queue_name=live_queue_name,
        )
        if live_queue_name
        else None
    )
    sources = _source_bindings(config, storage, storage_credential)
    _cosmos_client, database = _cosmos(credential)
    ledger = SourceLedger(
        CosmosDocumentStore(
            database.get_container_client(
                _required_env("FINALIZER_LEDGER_CONTAINER")
            )
        )
    )
    recovery = _recovery_store(
        storage,
        storage_credential,
        delete_landing_enabled=config.delete_landing_enabled,
    )
    publisher, catalog = _publisher(config.mode, source_config, storage)

    if config.mode is FinalizerMode.ACTIVE:
        # The same AudioCatalog session writes SOH and reads it back while
        # enriching the canonical manifest. This preserves Cosmos session
        # consistency; a second client could miss the just-written record.
        soh_store: Any = catalog
        admission, latest_state = _redis_runtime(config)
    else:
        soh_store = ShadowSohStore()
        admission = None
        latest_state = None

    try:
        from geo_site import locate
    except ImportError as exc:
        raise RuntimeConfigurationError(
            "the offline government geo_site resolver is missing from the image"
        ) from exc

    resolver = GovMetadataResolver(
        locate=locate,
        max_future_skew_ms=config.max_future_skew_ms,
    )
    voice = build_voice_classifier()
    finalizer = BlobFinalizer(
        config,
        source_config,
        ledger=ledger,
        publisher=publisher,
        soh_store=soh_store,
        voice=voice,
        admission=admission,
        recovery=recovery if config.mode is FinalizerMode.ACTIVE else None,
        resolver=resolver,
        latest_state=latest_state,
    )
    cleanup_verifier = (
        CanonicalCleanupVerifier(
            ledger=ledger,
            source_config=source_config,
            resolver=resolver,
            publisher=publisher,
            voice=voice,
            voice_threshold=config.voice_threshold,
        )
        if config.delete_landing_enabled
        else None
    )
    return BlobFinalizerWorker(
        config,
        worker_config,
        source_config,
        queue_client=queue,
        live_queue_client=live_queue,
        finalizer=finalizer,
        ledger=ledger,
        recovery=recovery,
        sources=sources,
        cleanup_verifier=cleanup_verifier,
    )


class _DisabledWorker:
    """Credential-free disabled worker returned by the production builder."""

    def __init__(
        self,
        config: FinalizerConfig,
        worker_config: WorkerConfig,
        source_config: SourceConfig,
    ) -> None:
        self.config = config
        self.worker_config = worker_config
        self.source_config = source_config

    def run_once(self) -> WorkerOutcome:
        return WorkerOutcome.DISABLED

    def run_forever(self, **_kwargs: Any) -> None:
        log.info("Blob Finalizer disabled; queue will not be consumed")


def _worker_lanes() -> int:
    """How many independent worker loops this process runs.

    Each lane is a SEPARATE Worker instance, not a thread inside one Worker.
    That matters: ``self.owner`` is the ledger lease identity, so sharing one
    Worker across threads would let two concurrent jobs hold the same owner and
    weaken per-source lease fencing if a duplicate generation is ever delivered
    twice. Separate instances keep every existing invariant — one in-flight job
    per Worker, one owner per Worker, unchanged visibility and claim handling.

    Defaults to 8, matching the deployed production configuration. Lanes past
    FINALIZER_LIVE_LANES are archive-only, so the added lanes drain the backlog
    without queueing behind the global live-admission token bucket.
    """
    raw = os.environ.get("FINALIZER_WORKER_CONCURRENCY", "8").strip() or "8"
    try:
        lanes = int(raw)
    except ValueError:
        raise RuntimeConfigurationError(
            "FINALIZER_WORKER_CONCURRENCY must be an integer"
        ) from None
    if not 1 <= lanes <= 32:
        raise RuntimeConfigurationError(
            "FINALIZER_WORKER_CONCURRENCY must be between 1 and 32"
        )
    return lanes


def _live_lanes(lanes: int) -> int:
    """How many lanes poll the priority (live) queue; the rest are archive-only.

    ``run_once`` polls the live queue first by design, so *every* lane that
    holds a live queue client will prefer live work. That is correct at one
    lane per process, but live publication is capped by a single global Redis
    token bucket (``FINALIZER_REDIS_RATE_PER_SECOND``): a lane waiting on that
    bucket is asleep, not working. With N lanes on M replicas, N*M lanes queue
    up behind a limit only a handful can pass, and archive-only work — which
    bypasses Redis entirely and has no such ceiling — is starved.

    Keeping live on a bounded subset preserves the exact single-lane live
    behaviour while letting the remaining lanes scale the backlog freely.
    Defaults to 2, matching the deployed production configuration: two live
    lanes per replica against FINALIZER_REDIS_RATE_PER_SECOND=25.
    """
    raw = os.environ.get("FINALIZER_LIVE_LANES", "2").strip() or "2"
    try:
        live = int(raw)
    except ValueError:
        raise RuntimeConfigurationError(
            "FINALIZER_LIVE_LANES must be an integer"
        ) from None
    if not 0 <= live <= lanes:
        raise RuntimeConfigurationError(
            "FINALIZER_LIVE_LANES must be between 0 and FINALIZER_WORKER_CONCURRENCY"
        )
    return live


def _run_lane(worker: Any, index: int, stop: threading.Event,
              idle_seconds: float) -> None:
    """Run one lane, and stop the whole process if it dies.

    A lane that raised and vanished would silently reduce throughput while the
    container still reported healthy. Failing the process instead lets the
    platform restart it and surfaces the fault.
    """
    try:
        worker.run_forever(stop=stop, idle_seconds=idle_seconds)
    except BaseException:  # noqa: BLE001 - deliberately broad; we re-raise via stop
        log.exception("worker lane %d terminated; stopping process", index)
        stop.set()


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("FINALIZER_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # Azure's HTTP logging policy emits request headers and one line per SDK
    # operation at INFO. Keep application telemetry readable and ensure a root
    # INFO setting never turns the SDK wire trace back on.
    logging.getLogger("azure").setLevel(logging.WARNING)
    lanes = _worker_lanes()
    idle_seconds = float(os.environ.get("FINALIZER_IDLE_POLL_S", "2"))
    stop = threading.Event()

    def request_stop(_signum: int, _frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    if lanes == 1:
        build_worker_from_env().run_forever(stop=stop, idle_seconds=idle_seconds)
        return

    live_lanes = _live_lanes(lanes)
    workers = [build_worker_from_env() for _ in range(lanes)]
    # Only lane 0 reconciles. The reconcile cursor is process-local and restarts
    # at the lexicographic beginning, so N reconcilers would re-scan the same
    # early prefix N times and never reach later devices any faster — pure
    # duplicated listing load on the landing container.
    for extra in workers[1:]:
        if hasattr(extra, "reconciler"):
            extra.reconciler = None
    # Lanes at or past the live cutoff never see the priority queue, so they
    # cannot park on the global publication rate limit. See _live_lanes.
    for archival in workers[live_lanes:]:
        archival.live_queue = None
    log.info(
        "Blob Finalizer starting %d worker lanes "
        "(lane 0 reconciles; %d live, %d archive-only)",
        lanes, live_lanes, lanes - live_lanes,
    )
    threads = [
        threading.Thread(
            target=_run_lane, args=(worker, i, stop, idle_seconds),
            name=f"finalizer-lane-{i}", daemon=False,
        )
        for i, worker in enumerate(workers)
    ]
    for thread in threads:
        thread.start()
    try:
        while any(t.is_alive() for t in threads):
            stop.wait(1.0)
            if stop.is_set():
                break
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=120)


if __name__ == "__main__":
    main()
