"""Durable, resumable source-processing ledger for Blob Finalizer jobs.

The canonical archive manifest is intentionally *not* a job journal.  Reader-
invisible provenance, retry progress, recent-delivery dispositions, and raw-
recovery proof live here instead.  A source is one immutable Blob generation:
``account/container/name@version-or-etag``.

The implementation uses small documents in a single Cosmos partition rather
than one ever-growing source document.  The source summary contains counters
and safety gates; each hour and recent event has its own idempotent document.
All mutations are ETag-CAS operations, and an owner lease fences concurrent
workers processing the same source.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Protocol


class LedgerError(RuntimeError):
    """Base class for durable-ledger failures."""


class LedgerConflict(LedgerError):
    """An ETag or ownership fence rejected a mutation."""


class InvalidTransition(LedgerError):
    """A state transition would weaken a completion invariant."""


class IncompleteSource(LedgerError):
    """Completion was requested before every required disposition existed."""


class LeaseLost(LedgerError):
    """The caller no longer owns the source-processing lease."""


class DocumentStore(Protocol):
    """Minimal conditional-document API used by :class:`SourceLedger`.

    Production uses :class:`CosmosDocumentStore`; tests can use the included
    in-memory implementation without importing the Azure SDK.
    """

    def read(self, source_key: str, document_id: str) -> dict | None: ...

    def create(self, source_key: str, body: dict) -> dict: ...

    def replace(self, source_key: str, body: dict, etag: str) -> dict: ...

    def write_child_and_summary(
        self,
        source_key: str,
        *,
        child: dict,
        summary: dict,
        summary_etag: str,
        child_etag: str | None = None,
    ) -> None: ...

    def query_kind(self, source_key: str, kind: str) -> Iterable[dict]: ...


class CosmosDocumentStore:
    """Adapter around a Cosmos container partitioned by ``/source_key``."""

    def __init__(self, container: Any) -> None:
        self._container = container

    def read(self, source_key: str, document_id: str) -> dict | None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            return self._container.read_item(
                item=document_id, partition_key=source_key
            )
        except CosmosResourceNotFoundError:
            return None

    def create(self, source_key: str, body: dict) -> dict:
        del source_key  # partition key is present in the body
        from azure.cosmos.exceptions import CosmosResourceExistsError

        try:
            return self._container.create_item(body=body)
        except CosmosResourceExistsError as exc:
            raise LedgerConflict(f"document already exists: {body['id']}") from exc

    def replace(self, source_key: str, body: dict, etag: str) -> dict:
        del source_key
        from azure.core import MatchConditions
        from azure.cosmos.exceptions import CosmosAccessConditionFailedError

        try:
            return self._container.replace_item(
                item=body["id"],
                body=body,
                etag=etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except CosmosAccessConditionFailedError as exc:
            raise LedgerConflict(f"stale ledger ETag: {body['id']}") from exc

    def write_child_and_summary(
        self,
        source_key: str,
        *,
        child: dict,
        summary: dict,
        summary_etag: str,
        child_etag: str | None = None,
    ) -> None:
        """Atomically create/repair a child and replace its source summary.

        Both documents use ``source_key`` as their partition key, so Cosmos can
        fence the lease-bearing summary and the disposition child in one
        transactional batch.  A stale owner therefore cannot leave a child
        behind after another worker acquires the source lease.
        """
        from azure.cosmos.exceptions import CosmosBatchOperationError

        execute = getattr(self._container, "execute_item_batch", None)
        if not callable(execute):
            raise LedgerError(
                "azure-cosmos transactional batch support is required for ledger writes"
            )
        if child_etag is None:
            child_operation: tuple = ("create", (child,))
        else:
            child_operation = (
                "replace",
                (child["id"], child),
                {"if_match_etag": child_etag},
            )
        operations = [
            child_operation,
            (
                "replace",
                (summary["id"], summary),
                {"if_match_etag": summary_etag},
            ),
        ]
        try:
            execute(batch_operations=operations, partition_key=source_key)
        except CosmosBatchOperationError as exc:
            if exc.status_code in {409, 412}:
                raise LedgerConflict(
                    f"ledger transactional conflict: {child['id']}"
                ) from exc
            raise LedgerError(
                f"ledger transactional batch failed with status {exc.status_code}"
            ) from exc

    def query_kind(self, source_key: str, kind: str) -> Iterable[dict]:
        return self._container.query_items(
            query="SELECT * FROM c WHERE c.source_key=@s AND c.kind=@k",
            parameters=[
                {"name": "@s", "value": source_key},
                {"name": "@k", "value": kind},
            ],
            partition_key=source_key,
        )


class MemoryDocumentStore:
    """Deterministic conditional store used by unit tests and local dry-runs."""

    def __init__(self) -> None:
        self.documents: dict[tuple[str, str], dict] = {}
        self._versions: dict[tuple[str, str], int] = {}

    def _result(self, key: tuple[str, str], body: dict) -> dict:
        out = copy.deepcopy(body)
        out["_etag"] = str(self._versions[key])
        return out

    def read(self, source_key: str, document_id: str) -> dict | None:
        key = (source_key, document_id)
        body = self.documents.get(key)
        return self._result(key, body) if body is not None else None

    def create(self, source_key: str, body: dict) -> dict:
        key = (source_key, body["id"])
        if key in self.documents:
            raise LedgerConflict(f"document already exists: {body['id']}")
        self._versions[key] = 1
        self.documents[key] = copy.deepcopy(body)
        return self._result(key, body)

    def replace(self, source_key: str, body: dict, etag: str) -> dict:
        key = (source_key, body["id"])
        if key not in self.documents or str(self._versions[key]) != str(etag):
            raise LedgerConflict(f"stale ledger ETag: {body['id']}")
        self._versions[key] += 1
        self.documents[key] = copy.deepcopy(body)
        return self._result(key, body)

    def write_child_and_summary(
        self,
        source_key: str,
        *,
        child: dict,
        summary: dict,
        summary_etag: str,
        child_etag: str | None = None,
    ) -> None:
        """Apply the same all-or-nothing preconditions as a Cosmos batch."""
        child_key = (source_key, child["id"])
        summary_key = (source_key, summary["id"])
        if (
            summary_key not in self.documents
            or str(self._versions[summary_key]) != str(summary_etag)
        ):
            raise LedgerConflict(f"stale ledger ETag: {summary['id']}")
        if child_etag is None:
            if child_key in self.documents:
                raise LedgerConflict(f"document already exists: {child['id']}")
        elif (
            child_key not in self.documents
            or str(self._versions[child_key]) != str(child_etag)
        ):
            raise LedgerConflict(f"stale ledger ETag: {child['id']}")

        # Preconditions are checked before either mutation, mirroring Cosmos'
        # same-partition transactional batch semantics.
        child_copy = copy.deepcopy(child)
        summary_copy = copy.deepcopy(summary)
        self._versions[child_key] = self._versions.get(child_key, 0) + 1
        self._versions[summary_key] += 1
        self.documents[child_key] = child_copy
        self.documents[summary_key] = summary_copy

    def query_kind(self, source_key: str, kind: str) -> Iterable[dict]:
        for (partition, _), body in sorted(self.documents.items()):
            if partition == source_key and body.get("kind") == kind:
                yield self.read(partition, body["id"])


@dataclass(frozen=True)
class Lease:
    source_key: str
    owner: str
    epoch: str
    expires_ms: int


@dataclass(frozen=True)
class DispatchClaim:
    """Short durable ownership fence around one queue enqueue attempt."""

    source_key: str
    owner: str
    epoch: str
    expires_ms: int


@dataclass(frozen=True)
class HourExpectation:
    """Descriptor-derived proof of every interval expected in one device-hour."""

    device_id: str
    hour_key: str
    expected_intervals: int
    expected_samples: int
    interval_identities_sha256: str

    @property
    def identity(self) -> str:
        return f"{self.device_id}/{self.hour_key}"

    def validate(self) -> None:
        if not self.device_id or not self.hour_key:
            raise InvalidTransition("hour expectation identity is incomplete")
        if self.expected_intervals < 0 or self.expected_samples < 0:
            raise InvalidTransition("hour expectation values cannot be negative")
        digest = self.interval_identities_sha256
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise InvalidTransition("hour expectation identity digest is invalid")

    def as_document(self) -> dict:
        self.validate()
        return {
            "identity": self.identity,
            "device_id": self.device_id,
            "hour_key": self.hour_key,
            "expected_intervals": self.expected_intervals,
            "expected_samples": self.expected_samples,
            "interval_identities_sha256": self.interval_identities_sha256,
        }


def normalize_hour_expectations(
    expectations: Iterable[HourExpectation],
) -> list[dict]:
    """Canonical small proof list suitable for durable retry comparison."""

    documents = sorted(
        (expectation.as_document() for expectation in expectations),
        key=lambda item: item["identity"],
    )
    identities = [item["identity"] for item in documents]
    if len(identities) != len(set(identities)):
        raise InvalidTransition("duplicate device-hour expectation")
    return documents


@dataclass(frozen=True)
class HourDisposition:
    device_id: str
    hour_key: str
    expected_intervals: int
    retained_intervals: int
    voice_omitted_intervals: int
    expected_samples: int
    retained_samples: int
    disposition: str
    interval_identities_sha256: str = ""
    transaction_id: str = ""
    audio_sha256: str = ""
    manifest_path: str = ""
    catalog_id_path: str = ""

    def validate(self) -> None:
        if self.disposition not in {"committed", "policy_omitted"}:
            raise InvalidTransition(f"invalid hour disposition: {self.disposition}")
        if min(
            self.expected_intervals,
            self.retained_intervals,
            self.voice_omitted_intervals,
            self.expected_samples,
            self.retained_samples,
        ) < 0:
            raise InvalidTransition("hour reconciliation values cannot be negative")
        if self.retained_intervals + self.voice_omitted_intervals != self.expected_intervals:
            raise InvalidTransition("retained + voice-omitted intervals must equal expected")
        digest = self.interval_identities_sha256
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise InvalidTransition("hour disposition identity digest is invalid")
        if self.disposition == "committed":
            if self.retained_intervals <= 0:
                raise InvalidTransition("committed hour must retain at least one interval")
            if not all(
                (self.transaction_id, self.audio_sha256,
                 self.manifest_path, self.catalog_id_path)
            ):
                raise InvalidTransition(
                    "committed hour requires manifest, catalog, transaction, and audio proof"
                )
        elif self.retained_intervals or self.retained_samples:
            raise InvalidTransition("policy-omitted hour cannot retain canonical samples")


_STATE_ORDER = {
    "received": 0,
    "decoding": 1,
    "archive_partial": 2,
    "archive_committed": 3,
    "recent_detection_pending": 4,
    "complete": 5,
    "raw_archived": 6,
    "raw_deleted": 7,
}
_ACKABLE_STATES = {"raw_archived", "raw_deleted"}


def _child_id(kind: str, value: str) -> str:
    digest = hashlib.sha256(value.encode()).hexdigest()
    return f"{kind}:{digest}"


class SourceLedger:
    """Monotonic source state with ETag-CAS and explicit completion proofs."""

    SUMMARY_ID = "source"
    DISPATCH_ID = "dispatch"

    def __init__(
        self,
        store: DocumentStore,
        *,
        clock_ms: Callable[[], int] | None = None,
        cas_retries: int = 8,
    ) -> None:
        self._store = store
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._cas_retries = cas_retries

    def receive(
        self,
        *,
        source_key: str,
        account: str,
        container: str,
        blob_name: str,
        immutable_version: str,
        source_sha256: str,
        source_size_bytes: int,
        raw_metadata: dict | None = None,
    ) -> dict:
        """Create the source summary, or validate an idempotent redelivery."""
        if (
            not source_key or not immutable_version or len(source_sha256) != 64
            or source_size_bytes < 0
        ):
            raise LedgerError("immutable source identity and SHA-256 are required")
        now = self._clock_ms()
        body = {
            "id": self.SUMMARY_ID,
            "source_key": source_key,
            "kind": "source",
            "schema_version": 1,
            "state": "received",
            "account": account,
            "container": container,
            "blob_name": blob_name,
            "immutable_version": immutable_version,
            "source_sha256": source_sha256,
            "source_size_bytes": source_size_bytes,
            "raw_metadata": copy.deepcopy(raw_metadata or {}),
            "expected_hours": None,
            "expected_hour_proofs": None,
            "committed_hours": 0,
            "decoded_hour_proofs": None,
            "decode_verified": False,
            "expected_recent_events": None,
            "settled_recent_events": 0,
            "soh_history_committed": False,
            "recovery_verified": False,
            "cleanup_status": "pending",
            "cleanup_verified": False,
            "delete_hold_verified": False,
            "created_ms": now,
            "updated_ms": now,
        }
        try:
            return self._store.create(source_key, body)
        except LedgerConflict:
            existing = self.require(source_key)
            identity = (
                existing.get("account"), existing.get("container"),
                existing.get("blob_name"), existing.get("immutable_version"),
                existing.get("source_sha256"), existing.get("source_size_bytes"),
            )
            proposed = (
                account, container, blob_name, immutable_version,
                source_sha256, source_size_bytes,
            )
            if identity != proposed:
                raise LedgerConflict("source key was reused for different immutable content")
            return existing

    def require(self, source_key: str) -> dict:
        body = self._store.read(source_key, self.SUMMARY_ID)
        if body is None:
            raise LedgerError(f"unknown source: {source_key}")
        return body

    def find(self, source_key: str) -> dict | None:
        """Read an optional summary without hiding Cosmos transport failures."""
        return self._store.read(source_key, self.SUMMARY_ID)

    @staticmethod
    def _dispatch_identity(document: Mapping[str, Any]) -> tuple:
        return tuple(
            document.get(field)
            for field in (
                "account",
                "container",
                "blob_name",
                "source_alias",
                "immutable_version",
                "source_size_bytes",
                "uploaded_ms",
            )
        )

    def claim_dispatch(
        self,
        *,
        source_key: str,
        owner: str,
        account: str,
        container: str,
        blob_name: str,
        source_alias: str,
        immutable_version: str,
        source_size_bytes: int,
        uploaded_ms: int,
        claim_ttl_ms: int,
        retry_after_ms: int,
    ) -> DispatchClaim | None:
        """Claim a bounded enqueue attempt, or suppress a recent durable send.

        The dispatch document can precede the source summary in the same
        partition. A successful queue send is suppressed until
        ``retry_after_ms``; a crash before send is recoverable after the short
        claim TTL. Conditional writes make this fence effective across replicas.
        """
        if (
            not source_key
            or not owner
            or not immutable_version
            or source_size_bytes < 0
            or uploaded_ms < 0
            or claim_ttl_ms <= 0
            or retry_after_ms <= claim_ttl_ms
        ):
            raise ValueError("complete dispatch identity and safe retry bounds are required")
        identity = {
            "account": account,
            "container": container,
            "blob_name": blob_name,
            "source_alias": source_alias,
            "immutable_version": immutable_version,
            "source_size_bytes": source_size_bytes,
            "uploaded_ms": uploaded_ms,
        }
        if any(not isinstance(identity[field], str) or not identity[field].strip()
               for field in (
                   "account", "container", "blob_name", "source_alias",
                   "immutable_version",
               )):
            raise ValueError("dispatch text identity fields must be non-empty")

        for _ in range(self._cas_retries):
            now = self._clock_ms()
            epoch = uuid.uuid4().hex
            existing = self._store.read(source_key, self.DISPATCH_ID)
            if existing is None:
                body = {
                    "id": self.DISPATCH_ID,
                    "source_key": source_key,
                    "kind": "dispatch",
                    "schema_version": 1,
                    **identity,
                    "state": "claimed",
                    "claim": {
                        "owner": owner,
                        "epoch": epoch,
                        "expires_ms": now + claim_ttl_ms,
                    },
                    "retry_after_ms": retry_after_ms,
                    "attempted_ms": now,
                    "next_enqueue_ms": 0,
                    "created_ms": now,
                    "updated_ms": now,
                }
                try:
                    self._store.create(source_key, body)
                except LedgerConflict:
                    continue
                return DispatchClaim(source_key, owner, epoch, now + claim_ttl_ms)

            if self._dispatch_identity(existing) != self._dispatch_identity(identity):
                raise LedgerConflict(
                    "dispatch source key was reused for a different generation"
                )
            state = existing.get("state")
            claim = existing.get("claim") or {}
            if state == "enqueued" and int(existing.get("next_enqueue_ms") or 0) > now:
                return None
            if state == "claimed" and int(claim.get("expires_ms") or 0) > now:
                return None
            if state not in {"claimed", "enqueued", "failed"}:
                raise LedgerConflict(f"unknown dispatch state: {state}")

            etag = existing.pop("_etag", None)
            if etag is None:
                raise LedgerError("dispatch read returned no ETag")
            existing["state"] = "claimed"
            existing["claim"] = {
                "owner": owner,
                "epoch": epoch,
                "expires_ms": now + claim_ttl_ms,
            }
            existing["retry_after_ms"] = retry_after_ms
            existing["attempted_ms"] = now
            existing["updated_ms"] = now
            try:
                self._store.replace(source_key, existing, etag)
            except LedgerConflict:
                continue
            return DispatchClaim(source_key, owner, epoch, now + claim_ttl_ms)
        raise LedgerConflict(f"dispatch CAS remained contended: {source_key}")

    def complete_dispatch(self, claim: DispatchClaim) -> dict:
        """Record successful queue acceptance under the current claim fence."""
        for _ in range(self._cas_retries):
            current = self._store.read(claim.source_key, self.DISPATCH_ID)
            if current is None:
                raise LedgerConflict("dispatch claim disappeared")
            etag = current.pop("_etag", None)
            active = current.get("claim") or {}
            if (
                current.get("state") != "claimed"
                or active.get("owner") != claim.owner
                or active.get("epoch") != claim.epoch
            ):
                raise LedgerConflict("dispatch claim was lost before completion")
            if etag is None:
                raise LedgerError("dispatch read returned no ETag")
            now = self._clock_ms()
            current["state"] = "enqueued"
            current["claim"] = None
            current["last_enqueued_ms"] = now
            current["next_enqueue_ms"] = now + int(current["retry_after_ms"])
            current["updated_ms"] = now
            try:
                return self._store.replace(claim.source_key, current, etag)
            except LedgerConflict:
                continue
        raise LedgerConflict(f"dispatch completion remained contended: {claim.source_key}")

    def fail_dispatch(self, claim: DispatchClaim) -> dict:
        """Release a failed send; an uncertain release still recovers by TTL."""
        for _ in range(self._cas_retries):
            current = self._store.read(claim.source_key, self.DISPATCH_ID)
            if current is None:
                raise LedgerConflict("dispatch claim disappeared")
            etag = current.pop("_etag", None)
            active = current.get("claim") or {}
            if (
                current.get("state") != "claimed"
                or active.get("owner") != claim.owner
                or active.get("epoch") != claim.epoch
            ):
                raise LedgerConflict("dispatch claim was lost before failure release")
            if etag is None:
                raise LedgerError("dispatch read returned no ETag")
            now = self._clock_ms()
            current["state"] = "failed"
            current["claim"] = None
            current["last_failed_ms"] = now
            current["next_enqueue_ms"] = now
            current["updated_ms"] = now
            try:
                return self._store.replace(claim.source_key, current, etag)
            except LedgerConflict:
                continue
        raise LedgerConflict(f"dispatch failure release remained contended: {claim.source_key}")

    def _mutate(self, source_key: str, fn: Callable[[dict], None]) -> dict:
        for _ in range(self._cas_retries):
            current = self.require(source_key)
            etag = current.pop("_etag", None)
            if etag is None:
                raise LedgerError("ledger read returned no ETag")
            fn(current)
            current["updated_ms"] = self._clock_ms()
            try:
                return self._store.replace(source_key, current, etag)
            except LedgerConflict:
                continue
        raise LedgerConflict(f"ledger CAS remained contended: {source_key}")

    def acquire(self, source_key: str, owner: str, ttl_ms: int) -> Lease:
        if not owner or ttl_ms <= 0:
            raise ValueError("owner and positive lease TTL are required")
        now = self._clock_ms()
        epoch = uuid.uuid4().hex

        def claim(doc: dict) -> None:
            previous = doc.get("lease") or {}
            if previous.get("expires_ms", 0) > now and previous.get("owner") != owner:
                raise LedgerConflict(f"source lease held by {previous.get('owner')}")
            doc["lease"] = {"owner": owner, "epoch": epoch, "expires_ms": now + ttl_ms}

        result = self._mutate(source_key, claim)
        lease = result["lease"]
        return Lease(source_key, lease["owner"], lease["epoch"], lease["expires_ms"])

    def renew(self, lease: Lease, ttl_ms: int) -> Lease:
        now = self._clock_ms()

        def renew_doc(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, now)
            doc["lease"]["expires_ms"] = now + ttl_ms

        result = self._mutate(lease.source_key, renew_doc)
        value = result["lease"]
        return Lease(lease.source_key, value["owner"], value["epoch"], value["expires_ms"])

    @staticmethod
    def _assert_lease_doc(doc: dict, lease: Lease, now_ms: int) -> None:
        current = doc.get("lease") or {}
        if (
            current.get("owner") != lease.owner
            or current.get("epoch") != lease.epoch
            or int(current.get("expires_ms") or 0) <= now_ms
        ):
            raise LeaseLost(f"source lease lost: {lease.source_key}")

    def assert_lease(self, lease: Lease) -> None:
        self._assert_lease_doc(self.require(lease.source_key), lease, self._clock_ms())

    def initialize_work(
        self,
        lease: Lease,
        *,
        hour_expectations: Iterable[HourExpectation],
        expected_recent_events: int,
    ) -> dict:
        normalized = normalize_hour_expectations(hour_expectations)
        expected_hours = len(normalized)
        if expected_recent_events < 0:
            raise ValueError("expected counts cannot be negative")

        def initialize(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            for field, value in (
                ("expected_hours", expected_hours),
                ("expected_hour_proofs", normalized),
                ("expected_recent_events", expected_recent_events),
            ):
                prior = doc.get(field)
                if prior is not None and prior != value:
                    raise LedgerConflict(f"{field} changed across retry: {prior} != {value}")
                doc[field] = value
            if _STATE_ORDER.get(doc.get("state", "received"), 0) <= _STATE_ORDER["decoding"]:
                self._advance_doc(doc, "decoding")

        return self._mutate(lease.source_key, initialize)

    def record_decode_complete(
        self, lease: Lease, hour_proofs: Iterable[HourExpectation]
    ) -> dict:
        """Fence completion on exact descriptor-versus-decoder reconciliation."""

        normalized = normalize_hour_expectations(hour_proofs)

        def verify(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            expected = doc.get("expected_hour_proofs")
            if expected is None:
                raise IncompleteSource("descriptor hour expectations are missing")
            if normalized != expected:
                raise IncompleteSource(
                    "decoded interval identities/counts/samples do not match descriptor"
                )
            prior = doc.get("decoded_hour_proofs")
            if prior is not None and prior != normalized:
                raise LedgerConflict("decoded hour proof changed across retry")
            doc["decoded_hour_proofs"] = copy.deepcopy(normalized)
            doc["decode_verified"] = True

        return self._mutate(lease.source_key, verify)

    def record_source_metadata(self, lease: Lease, raw_metadata: dict) -> dict:
        """Persist the complete accepted packet metadata outside the manifest."""
        if not isinstance(raw_metadata, dict):
            raise ValueError("source metadata must be a mapping")

        def record(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            prior = doc.get("raw_metadata") or {}
            if prior and prior != raw_metadata:
                raise LedgerConflict("source metadata changed across retry")
            doc["raw_metadata"] = copy.deepcopy(raw_metadata)

        return self._mutate(lease.source_key, record)

    def transition(self, lease: Lease, state: str) -> dict:
        if state == "raw_deleted":
            raise InvalidTransition(
                "raw_deleted requires an atomic deletion receipt"
            )

        def change(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            self._validate_gate(doc, state)
            self._advance_doc(doc, state)

        return self._mutate(lease.source_key, change)

    @staticmethod
    def _advance_doc(doc: dict, state: str) -> None:
        if state == "quarantined":
            doc["state"] = state
            return
        if state not in _STATE_ORDER:
            raise InvalidTransition(f"unknown source state: {state}")
        current = doc.get("state", "received")
        if current == "quarantined":
            raise InvalidTransition("quarantined source cannot advance automatically")
        if _STATE_ORDER[state] < _STATE_ORDER[current]:
            raise InvalidTransition(f"state regression: {current} -> {state}")
        if (
            current in _ACKABLE_STATES
            and state != current
            and not (current == "raw_archived" and state == "raw_deleted")
        ):
            raise InvalidTransition(f"terminal source cannot change disposition: {current}")
        doc["state"] = state

    @staticmethod
    def _validate_gate(doc: dict, state: str) -> None:
        expected_hours = doc.get("expected_hours")
        expected_events = doc.get("expected_recent_events")
        if state in {"archive_committed", "recent_detection_pending", "complete",
                     "raw_archived", "raw_deleted"}:
            if doc.get("decode_verified") is not True:
                raise IncompleteSource(
                    "decoded intervals have not reconciled to the packet descriptor"
                )
            if expected_hours is None or doc.get("committed_hours") != expected_hours:
                raise IncompleteSource("not every expected device-hour is reconciled")
            if not doc.get("soh_history_committed"):
                raise IncompleteSource("SOH history has not committed")
        if state in {"complete", "raw_archived", "raw_deleted"}:
            if expected_events is None or doc.get("settled_recent_events") != expected_events:
                raise IncompleteSource("recent detector delivery is not fully settled")
        if state in {"raw_archived", "raw_deleted"} and not doc.get("recovery_verified"):
            raise IncompleteSource("raw recovery checksum proof is missing")
        if state == "raw_deleted":
            if doc.get("cleanup_verified") is not True:
                raise IncompleteSource("canonical cleanup proof is missing")
            if doc.get("delete_hold_verified") is not True:
                raise IncompleteSource("temporary delete-hold proof is missing")

    def record_hour(self, lease: Lease, disposition: HourDisposition) -> dict:
        disposition.validate()
        identity = f"{disposition.device_id}/{disposition.hour_key}"
        summary = self.require(lease.source_key)
        self._assert_lease_doc(summary, lease, self._clock_ms())
        expected = {
            proof.get("identity"): proof
            for proof in summary.get("expected_hour_proofs") or []
        }.get(identity)
        if expected is None:
            raise IncompleteSource(f"unexpected decoded device-hour: {identity}")
        actual_proof = {
            "identity": identity,
            "device_id": disposition.device_id,
            "hour_key": disposition.hour_key,
            "expected_intervals": disposition.expected_intervals,
            "expected_samples": disposition.expected_samples,
            "interval_identities_sha256": (
                disposition.interval_identities_sha256
            ),
        }
        if actual_proof != expected:
            raise IncompleteSource(
                f"decoded hour does not match descriptor expectation: {identity}"
            )
        doc_id = _child_id("hour", identity)
        body = {
            "id": doc_id,
            "source_key": lease.source_key,
            "kind": "hour",
            "schema_version": 1,
            "identity": identity,
            **disposition.__dict__,
            "committed_ms": self._clock_ms(),
        }

        def validate_existing(existing: dict) -> None:
            comparable = {k: v for k, v in existing.items() if not k.startswith("_")}
            proposed = {k: v for k, v in body.items() if not k.startswith("_")}
            comparable.pop("committed_ms", None)
            proposed.pop("committed_ms", None)
            comparable.pop("summary_counted", None)
            proposed.pop("summary_counted", None)
            if comparable != proposed:
                raise LedgerConflict(f"hour disposition changed across retry: {identity}")

        return self._record_counted_child(
            lease,
            body=body,
            counter_field="committed_hours",
            expected_field="expected_hours",
            uninitialized_message="expected hour count was not initialized",
            overflow_message="more hour dispositions than expected",
            partial_state="archive_partial",
            validate_existing=validate_existing,
        )

    def record_event(
        self,
        lease: Lease,
        *,
        event_id: str,
        disposition: str,
        stream: str,
        redis_id: str = "",
    ) -> dict:
        if disposition not in {"delivered", "duplicate", "expired", "invalid_time"}:
            raise InvalidTransition(f"invalid event disposition: {disposition}")
        doc_id = _child_id("event", event_id)
        body = {
            "id": doc_id,
            "source_key": lease.source_key,
            "kind": "event",
            "schema_version": 1,
            "event_id": event_id,
            "disposition": disposition,
            "stream": stream,
            "redis_id": redis_id,
            "settled_ms": self._clock_ms(),
        }

        def validate_existing(existing: dict) -> None:
            # A duplicate observation may add the original Redis id, but no retry
            # may turn a settled event into a second publish attempt.
            if existing.get("event_id") != event_id:
                raise LedgerConflict("event document hash collision")

        return self._record_counted_child(
            lease,
            body=body,
            counter_field="settled_recent_events",
            expected_field="expected_recent_events",
            uninitialized_message="expected event count was not initialized",
            overflow_message="more event dispositions than expected",
            partial_state=None,
            validate_existing=validate_existing,
        )

    def _record_counted_child(
        self,
        lease: Lease,
        *,
        body: dict,
        counter_field: str,
        expected_field: str,
        uninitialized_message: str,
        overflow_message: str,
        partial_state: str | None,
        validate_existing: Callable[[dict], None],
    ) -> dict:
        """Atomically converge an idempotent child and its summary counter.

        New writes create the child and increment the lease-bearing source
        summary in a single same-partition transaction.  Children written by a
        pre-transactional release have no ``summary_counted`` marker; retrying
        one repairs the authoritative counter from all visible child documents
        and adds that marker in the same transaction.  This covers both crash
        windows of the old implementation: after child creation and after the
        separate summary increment.
        """
        source_key = lease.source_key
        doc_id = body["id"]
        kind = body["kind"]

        for _ in range(self._cas_retries):
            existing = self._store.read(source_key, doc_id)
            if existing is not None:
                validate_existing(existing)
                self.assert_lease(lease)
                if existing.get("summary_counted") is True:
                    return existing

                child_etag = existing.get("_etag")
                if child_etag is None:
                    raise LedgerError("ledger child read returned no ETag")
                child = {
                    key: copy.deepcopy(value)
                    for key, value in existing.items()
                    if not key.startswith("_")
                }
                child["summary_counted"] = True

                # Legacy children may or may not have reached the old, separate
                # counter increment.  Count durable child identities instead of
                # blindly incrementing and potentially double-counting them.
                observed_ids = {
                    str(item.get("id"))
                    for item in self._store.query_kind(source_key, kind)
                    if item.get("id")
                }
                observed_ids.add(doc_id)
                observed_count = len(observed_ids)

                current = self.require(source_key)
                summary_etag = current.pop("_etag", None)
                if summary_etag is None:
                    raise LedgerError("ledger read returned no ETag")
                self._assert_lease_doc(current, lease, self._clock_ms())
                expected = current.get(expected_field)
                if expected is None:
                    raise IncompleteSource(uninitialized_message)
                current_count = int(current.get(counter_field) or 0)
                desired_count = max(current_count, observed_count)
                if desired_count > expected:
                    raise LedgerConflict(overflow_message)
                current[counter_field] = desired_count
                self._advance_partial(current, partial_state)
                current["updated_ms"] = self._clock_ms()
                try:
                    self._store.write_child_and_summary(
                        source_key,
                        child=child,
                        summary=current,
                        summary_etag=summary_etag,
                        child_etag=child_etag,
                    )
                except LedgerConflict:
                    continue
                return self._store.read(source_key, doc_id) or child

            current = self.require(source_key)
            summary_etag = current.pop("_etag", None)
            if summary_etag is None:
                raise LedgerError("ledger read returned no ETag")
            self._assert_lease_doc(current, lease, self._clock_ms())
            expected = current.get(expected_field)
            if expected is None:
                raise IncompleteSource(uninitialized_message)
            value = int(current.get(counter_field) or 0) + 1
            if value > expected:
                raise LedgerConflict(overflow_message)
            current[counter_field] = value
            self._advance_partial(current, partial_state)
            current["updated_ms"] = self._clock_ms()
            child = copy.deepcopy(body)
            child["summary_counted"] = True
            try:
                self._store.write_child_and_summary(
                    source_key,
                    child=child,
                    summary=current,
                    summary_etag=summary_etag,
                )
            except LedgerConflict:
                continue
            return self._store.read(source_key, doc_id) or child

        raise LedgerConflict(f"ledger child CAS remained contended: {source_key}/{doc_id}")

    @staticmethod
    def _advance_partial(doc: dict, partial_state: str | None) -> None:
        if partial_state is None:
            return
        current = doc.get("state", "received")
        if current == "quarantined":
            raise InvalidTransition("quarantined source cannot record new dispositions")
        if _STATE_ORDER.get(current, 0) <= _STATE_ORDER[partial_state]:
            SourceLedger._advance_doc(doc, partial_state)

    def record_soh_history(self, lease: Lease, *, record_id: str) -> dict:
        return self.record_soh_history_many(lease, record_ids=[record_id])

    def record_soh_history_many(
        self, lease: Lease, *, record_ids: Iterable[str]
    ) -> dict:
        normalized = sorted(set(str(value).strip() for value in record_ids if str(value).strip()))
        if not normalized:
            raise ValueError("at least one SOH history record id is required")

        def mark(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            prior = doc.get("soh_history_record_ids")
            if prior and prior != normalized:
                raise LedgerConflict("SOH history identity changed across retry")
            doc["soh_history_record_ids"] = normalized
            doc["soh_disposition"] = "written"
            doc["soh_history_committed"] = True

        return self._mutate(lease.source_key, mark)

    def record_soh_absent(self, lease: Lease) -> dict:
        """Settle the SOH requirement when the accepted packet has no SOH."""

        def mark(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            if doc.get("soh_disposition") == "written":
                raise LedgerConflict("cannot replace committed SOH with absent")
            doc["soh_history_record_ids"] = []
            doc["soh_disposition"] = "not_present"
            doc["soh_history_committed"] = True

        return self._mutate(lease.source_key, mark)

    def record_recovery(
        self,
        lease: Lease,
        *,
        recovery_container: str,
        recovery_blob: str,
        recovery_etag: str,
        recovery_sha256: str,
        bytes_verified: int,
    ) -> dict:
        summary = self.require(lease.source_key)
        self._assert_lease_doc(summary, lease, self._clock_ms())
        if recovery_sha256 != summary.get("source_sha256"):
            raise LedgerConflict("recovery checksum differs from accepted source")
        if bytes_verified != summary.get("source_size_bytes"):
            raise LedgerConflict("recovery length differs from accepted source")
        if not recovery_container or not recovery_blob or not recovery_etag or bytes_verified < 0:
            raise ValueError("complete raw recovery proof is required")
        proof = {
            "id": "recovery",
            "source_key": lease.source_key,
            "kind": "recovery",
            "schema_version": 1,
            "container": recovery_container,
            "blob": recovery_blob,
            "etag": recovery_etag,
            "sha256": recovery_sha256,
            "bytes_verified": bytes_verified,
            "verified_ms": self._clock_ms(),
        }
        existing = self._store.read(lease.source_key, "recovery")
        if existing is None:
            self._store.create(lease.source_key, proof)
        elif any(existing.get(k) != proof.get(k) for k in
                 ("container", "blob", "etag", "sha256", "bytes_verified")):
            raise LedgerConflict("raw recovery proof changed across retry")

        def mark(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            doc["recovery_verified"] = True
            doc["recovery_blob"] = recovery_blob
            doc["recovery_etag"] = recovery_etag

        return self._mutate(lease.source_key, mark)

    def current_recovery(self, source_key: str) -> dict | None:
        proof = self._store.read(source_key, "recovery")
        if proof is None:
            return None
        summary = self.require(source_key)
        if summary.get("recovery_verified") is not True:
            raise LedgerError("recovery proof exists without a verified summary")
        return proof

    def current_cleanup(self, source_key: str) -> dict | None:
        summary = self.require(source_key)
        proof_id = str(summary.get("cleanup_proof_id") or "")
        if not proof_id:
            return None
        if summary.get("cleanup_verified") is not True:
            raise LedgerError("cleanup proof pointer exists without a verified summary")
        proof = self._store.read(source_key, proof_id)
        if proof is None:
            raise LedgerError("cleanup summary pointer has no proof document")
        if (
            proof.get("id") != proof_id
            or proof.get("source_key") != source_key
            or proof.get("kind") != "cleanup"
        ):
            raise LedgerError("cleanup proof identity disagrees with its summary pointer")
        return proof

    def record_cleanup_verification(
        self,
        lease: Lease,
        *,
        proof_sha256: str,
        coverage_sha256: str,
        source_intervals: int,
        retained_intervals: int,
        retained_samples: int,
        current_hours: Iterable[Mapping[str, Any]],
        soh_record_ids: Iterable[str],
        soh_documents_sha256: str,
    ) -> dict:
        """Persist the live Blob/Cosmos/source-coverage proof for deletion.

        Canonical hours can legitimately be superseded by later merges.  Each
        verification therefore gets a content-addressed child and the summary
        points at the newest proof, rather than treating the original archive
        transaction as permanently current.
        """

        def digest(value: str, label: str) -> str:
            normalized = str(value).strip().lower()
            if len(normalized) != 64 or any(
                char not in "0123456789abcdef" for char in normalized
            ):
                raise ValueError(f"{label} must be a lower-case SHA-256 digest")
            return normalized

        proof_digest = digest(proof_sha256, "cleanup proof")
        coverage_digest = digest(coverage_sha256, "source coverage")
        soh_documents_digest = digest(
            soh_documents_sha256, "source SOH documents"
        )
        if min(source_intervals, retained_intervals, retained_samples) < 0:
            raise ValueError("cleanup coverage counts cannot be negative")
        if retained_intervals > source_intervals:
            raise ValueError("retained cleanup intervals exceed source intervals")
        hours = sorted(
            (copy.deepcopy(dict(item)) for item in current_hours),
            key=lambda item: str(item.get("identity") or ""),
        )
        required_hour_fields = {
            "identity",
            "device_id",
            "origin",
            "hour_key",
            "manifest_path",
            "catalog_id_path",
            "transaction_id",
            "audio_sha256",
            "manifest_sha256",
            "archive_pcm_sha256",
            "catalog_etag",
            "catalog_document_sha256",
            "retained_identities_sha256",
            "voice_omitted_identities_sha256",
        }
        if not hours or any(
            not required_hour_fields.issubset(item)
            or any(not str(item.get(field) or "").strip() for field in required_hour_fields)
            for item in hours
        ):
            raise ValueError("complete current canonical hour proofs are required")
        if len(hours) != len({str(item["identity"]) for item in hours}):
            raise ValueError("cleanup proof contains duplicate canonical hours")
        ids = sorted(set(str(value).strip() for value in soh_record_ids if str(value).strip()))
        if not ids:
            raise ValueError("cleanup proof requires nonempty SOH record identities")

        summary = self.require(lease.source_key)
        self._assert_lease_doc(summary, lease, self._clock_ms())
        if summary.get("state") != "raw_archived":
            raise InvalidTransition("cleanup verification requires raw_archived state")
        if summary.get("recovery_verified") is not True:
            raise IncompleteSource("cleanup verification requires raw recovery proof")
        if summary.get("soh_disposition") != "written":
            raise IncompleteSource("cleanup verification requires written SOH")
        if sorted(summary.get("soh_history_record_ids") or []) != ids:
            raise LedgerConflict("cleanup SOH identities differ from the source ledger")
        if int(summary.get("expected_hours") or 0) != len(hours):
            raise IncompleteSource("cleanup proof does not cover every expected hour")

        document_id = f"cleanup:{proof_digest}"
        body = {
            "id": document_id,
            "source_key": lease.source_key,
            "kind": "cleanup",
            "schema_version": 1,
            "proof_sha256": proof_digest,
            "coverage_sha256": coverage_digest,
            "source_intervals": int(source_intervals),
            "retained_intervals": int(retained_intervals),
            "retained_samples": int(retained_samples),
            "current_hours": hours,
            "soh_record_ids": ids,
            "soh_documents_sha256": soh_documents_digest,
            "verified_ms": self._clock_ms(),
        }
        existing = self._store.read(lease.source_key, document_id)
        if existing is None:
            self._store.create(lease.source_key, body)
        elif any(
            existing.get(field) != body.get(field)
            for field in (
                "proof_sha256",
                "coverage_sha256",
                "source_intervals",
                "retained_intervals",
                "retained_samples",
                "current_hours",
                "soh_record_ids",
                "soh_documents_sha256",
            )
        ):
            raise LedgerConflict("content-addressed cleanup proof changed")

        def mark(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            if doc.get("state") != "raw_archived":
                raise InvalidTransition("cleanup proof cannot attach after deletion")
            doc["cleanup_status"] = "verified"
            doc["cleanup_verified"] = True
            doc["cleanup_proof_id"] = document_id
            doc.pop("cleanup_reason", None)

        return self._mutate(lease.source_key, mark)

    def record_cleanup_ineligible(self, lease: Lease, *, reason: str) -> dict:
        """Settle an immutable proof failure without deleting or hot-looping."""

        normalized = " ".join(str(reason).split())[:512]
        if not normalized:
            raise ValueError("cleanup ineligibility reason is required")

        def mark(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            if doc.get("state") != "raw_archived":
                raise InvalidTransition("cleanup ineligibility requires raw_archived")
            doc["cleanup_status"] = "ineligible"
            doc["cleanup_verified"] = False
            doc["cleanup_reason"] = normalized
            doc["cleanup_checked_ms"] = self._clock_ms()

        return self._mutate(lease.source_key, mark)

    def record_delete_hold(
        self,
        lease: Lease,
        *,
        container: str,
        blob: str,
        etag: str,
        sha256: str,
        bytes_verified: int,
    ) -> dict:
        """Persist a fully reread temporary copy before landing deletion."""

        summary = self.require(lease.source_key)
        self._assert_lease_doc(summary, lease, self._clock_ms())
        if summary.get("state") != "raw_archived":
            raise InvalidTransition("delete hold requires raw_archived state")
        if summary.get("cleanup_verified") is not True:
            raise IncompleteSource("delete hold requires canonical cleanup proof")
        if sha256 != summary.get("source_sha256"):
            raise LedgerConflict("delete-hold checksum differs from accepted source")
        if bytes_verified != summary.get("source_size_bytes"):
            raise LedgerConflict("delete-hold length differs from accepted source")
        if not container or not blob or not etag or bytes_verified < 0:
            raise ValueError("complete delete-hold proof is required")
        proof_id = "delete-hold:" + hashlib.sha256(
            f"{container}\0{blob}\0{etag}".encode()
        ).hexdigest()
        body = {
            "id": proof_id,
            "source_key": lease.source_key,
            "kind": "delete_hold",
            "schema_version": 1,
            "container": container,
            "blob": blob,
            "etag": etag,
            "sha256": sha256,
            "bytes_verified": bytes_verified,
            "verified_ms": self._clock_ms(),
        }
        existing = self._store.read(lease.source_key, proof_id)
        if existing is None:
            self._store.create(lease.source_key, body)
        elif any(
            existing.get(field) != body.get(field)
            for field in ("container", "blob", "etag", "sha256", "bytes_verified")
        ):
            raise LedgerConflict("content-addressed delete-hold proof changed")

        def mark(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            if doc.get("state") != "raw_archived":
                raise InvalidTransition("delete hold cannot attach after deletion")
            doc["delete_hold_verified"] = True
            doc["delete_hold_proof_id"] = proof_id

        return self._mutate(lease.source_key, mark)

    def current_delete_hold(self, source_key: str) -> dict | None:
        summary = self.require(source_key)
        proof_id = str(summary.get("delete_hold_proof_id") or "")
        if not proof_id:
            return None
        if summary.get("delete_hold_verified") is not True:
            raise LedgerError(
                "delete-hold proof pointer exists without a verified summary"
            )
        proof = self._store.read(source_key, proof_id)
        if proof is None:
            raise LedgerError("delete-hold summary pointer has no proof document")
        if (
            proof.get("id") != proof_id
            or proof.get("source_key") != source_key
            or proof.get("kind") != "delete_hold"
        ):
            raise LedgerError(
                "delete-hold proof identity disagrees with its summary pointer"
            )
        return proof

    def record_source_deleted(
        self,
        lease: Lease,
        *,
        deleted: bool,
        already_absent: bool,
    ) -> dict:
        """Atomically write the deletion receipt and terminal summary state."""

        if bool(deleted) == bool(already_absent):
            raise ValueError("deletion receipt requires exactly one terminal outcome")
        current = self.require(lease.source_key)
        summary_etag = current.pop("_etag", None)
        if summary_etag is None:
            raise LedgerError("ledger read returned no ETag")
        self._assert_lease_doc(current, lease, self._clock_ms())
        self._validate_gate(current, "raw_deleted")
        cleanup_id = str(current.get("cleanup_proof_id") or "")
        hold_id = str(current.get("delete_hold_proof_id") or "")
        if not cleanup_id or not hold_id:
            raise IncompleteSource("deletion receipt proof pointers are missing")
        self._advance_doc(current, "raw_deleted")
        now = self._clock_ms()
        current["deleted_ms"] = now
        current["updated_ms"] = now
        receipt = {
            "id": "deletion",
            "source_key": lease.source_key,
            "kind": "deletion",
            "schema_version": 1,
            "cleanup_proof_id": cleanup_id,
            "delete_hold_proof_id": hold_id,
            "source_sha256": current.get("source_sha256"),
            "source_size_bytes": current.get("source_size_bytes"),
            "immutable_version": current.get("immutable_version"),
            "deleted": bool(deleted),
            "already_absent": bool(already_absent),
            "deleted_ms": now,
        }
        existing = self._store.read(lease.source_key, "deletion")
        if existing is not None:
            if any(
                existing.get(field) != receipt.get(field)
                for field in (
                    "cleanup_proof_id",
                    "delete_hold_proof_id",
                    "source_sha256",
                    "source_size_bytes",
                    "immutable_version",
                    "deleted",
                    "already_absent",
                )
            ):
                raise LedgerConflict("source deletion receipt changed across retry")
            return self.require(lease.source_key)
        self._store.write_child_and_summary(
            lease.source_key,
            child=receipt,
            summary=current,
            summary_etag=summary_etag,
        )
        return self.require(lease.source_key)

    def quarantine(self, lease: Lease, *, reason: str) -> dict:
        """Mark investigation state without authorizing queue acknowledgement."""
        if not reason:
            raise ValueError("quarantine reason is required")

        def mark(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            doc["quarantine_reason"] = reason
            doc["state"] = "quarantined"

        return self._mutate(lease.source_key, mark)

    def record_verified_quarantine(
        self,
        lease: Lease,
        *,
        reason: str,
        container: str,
        blob: str,
        etag: str,
        sha256: str,
        bytes_verified: int,
    ) -> dict:
        """Persist a full checksum proof before a poison queue job may ACK."""
        summary = self.require(lease.source_key)
        self._assert_lease_doc(summary, lease, self._clock_ms())
        if sha256 != summary.get("source_sha256"):
            raise LedgerConflict("quarantine checksum differs from accepted source")
        if bytes_verified != summary.get("source_size_bytes"):
            raise LedgerConflict("quarantine length differs from accepted source")
        if not reason or not container or not blob or not etag or bytes_verified < 0:
            raise ValueError("complete verified quarantine proof is required")
        proof = {
            "id": "quarantine",
            "source_key": lease.source_key,
            "kind": "quarantine",
            "schema_version": 1,
            "reason": reason,
            "container": container,
            "blob": blob,
            "etag": etag,
            "sha256": sha256,
            "bytes_verified": bytes_verified,
            "verified_ms": self._clock_ms(),
        }
        existing = self._store.read(lease.source_key, "quarantine")
        if existing is None:
            self._store.create(lease.source_key, proof)
        elif any(existing.get(key) != proof.get(key) for key in (
            "reason", "container", "blob", "etag", "sha256", "bytes_verified"
        )):
            raise LedgerConflict("quarantine proof changed across retry")

        def mark(doc: dict) -> None:
            self._assert_lease_doc(doc, lease, self._clock_ms())
            doc["quarantine_reason"] = reason
            doc["quarantine_verified"] = True
            doc["quarantine_blob"] = blob
            doc["state"] = "quarantined"

        return self._mutate(lease.source_key, mark)

    def ack_allowed(self, source_key: str) -> bool:
        summary = self.require(source_key)
        return (
            summary.get("state") in _ACKABLE_STATES
            or summary.get("state") == "quarantined"
            and summary.get("quarantine_verified") is True
        )

    def reconciliation(self, source_key: str) -> dict:
        summary = self.require(source_key)
        hours = list(self._store.query_kind(source_key, "hour"))
        events = list(self._store.query_kind(source_key, "event"))
        cleanup_proof = None
        cleanup_proof_id = summary.get("cleanup_proof_id")
        if cleanup_proof_id:
            cleanup_proof = self._store.read(source_key, str(cleanup_proof_id))
        delete_hold_proof = None
        delete_hold_proof_id = summary.get("delete_hold_proof_id")
        if delete_hold_proof_id:
            delete_hold_proof = self._store.read(
                source_key, str(delete_hold_proof_id)
            )
        return {
            "source_key": source_key,
            "state": summary.get("state"),
            "expected_hours": summary.get("expected_hours"),
            "expected_hour_proofs": copy.deepcopy(
                summary.get("expected_hour_proofs")
            ),
            "hour_documents": len(hours),
            "decode_verified": summary.get("decode_verified") is True,
            "decoded_hour_proofs": copy.deepcopy(
                summary.get("decoded_hour_proofs")
            ),
            "expected_recent_events": summary.get("expected_recent_events"),
            "event_documents": len(events),
            "source_sha256": summary.get("source_sha256"),
            "recovery_verified": bool(summary.get("recovery_verified")),
            "soh_disposition": summary.get("soh_disposition"),
            "soh_history_record_ids": list(
                summary.get("soh_history_record_ids") or []
            ),
            "cleanup_status": summary.get("cleanup_status"),
            "cleanup_verified": bool(summary.get("cleanup_verified")),
            "cleanup_proof": cleanup_proof,
            "delete_hold_verified": bool(summary.get("delete_hold_verified")),
            "delete_hold_proof": delete_hold_proof,
            "hours": hours,
            "events": events,
        }


def canonical_source_key(
    account: str, container: str, blob_name: str, immutable_version: str
) -> str:
    """Return a stable opaque partition key without leaking credentials."""
    material = json.dumps(
        [account, container, blob_name, immutable_version],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode()).hexdigest()
