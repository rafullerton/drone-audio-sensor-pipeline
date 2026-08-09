"""Strict immutable jobs and safe Azure Storage Queue message ownership."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .models import SourceRef


class QueueJobError(ValueError):
    """A queue payload is not a complete immutable-source job."""


class QueueLeaseError(RuntimeError):
    """Queue visibility ownership could not be maintained."""


class QueueRenewalError(QueueLeaseError):
    def __init__(self, message: str, cause: BaseException) -> None:
        super().__init__(message)
        self.cause = cause


class QueueLeaseErrors(QueueLeaseError):
    """Both worker processing and visibility renewal failed."""

    def __init__(self, body_error: BaseException, renewal_error: BaseException) -> None:
        super().__init__(
            f"worker failed with {body_error!r}; queue renewal also failed with "
            f"{renewal_error!r}"
        )
        self.body_error = body_error
        self.renewal_error = renewal_error


class QueueAckRefused(QueueLeaseError):
    """Neither durable completion nor verified quarantine permitted an ACK."""


@dataclass(frozen=True)
class QueueJob:
    """One exact landing Blob generation, never merely a mutable name."""

    account: str
    container: str
    name: str
    source_alias: str
    size_bytes: int
    etag: str = ""
    version_id: str = ""
    uploaded_ms: int = 0
    archive_only: bool = False

    def __post_init__(self) -> None:
        for field_name in ("account", "container", "name", "source_alias"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"source {field_name} must be a non-empty string")
        for field_name in ("etag", "version_id"):
            if not isinstance(getattr(self, field_name), str):
                raise ValueError(f"source {field_name} must be a string")
        if isinstance(self.uploaded_ms, bool) or not isinstance(self.uploaded_ms, int):
            raise ValueError("source uploaded_ms must be an integer")
        if not isinstance(self.archive_only, bool):
            raise ValueError("source archive_only must be a boolean")
        # SourceRef owns the immutable identity validation.
        SourceRef(
            account=self.account,
            container=self.container,
            name=self.name,
            etag=self.etag,
            version_id=self.version_id,
            uploaded_ms=self.uploaded_ms,
        )
        if isinstance(self.size_bytes, bool) or not isinstance(self.size_bytes, int):
            raise ValueError("source size_bytes must be an integer")
        if self.size_bytes < 0:
            raise ValueError("source size_bytes cannot be negative")
        if "://" in self.account or "/" in self.account:
            raise ValueError("source account must be an account name, not a URL")
        if "://" in self.name or "?" in self.name or "#" in self.name:
            raise ValueError("source name must not contain a URL or credentials")

    @property
    def source(self) -> SourceRef:
        return SourceRef(
            account=self.account,
            container=self.container,
            name=self.name,
            etag=self.etag,
            version_id=self.version_id,
            uploaded_ms=self.uploaded_ms,
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "schema_version": 1,
                "account": self.account,
                "container": self.container,
                "name": self.name,
                "source_alias": self.source_alias,
                "size_bytes": self.size_bytes,
                "etag": self.etag,
                "version_id": self.version_id,
                "uploaded_ms": self.uploaded_ms,
                "archive_only": self.archive_only,
            },
            separators=(",", ":"),
            sort_keys=True,
        )


def parse_queue_job(content: str | bytes) -> QueueJob:
    """Parse a trusted dispatcher envelope and reject mutable bare-name jobs."""

    if isinstance(content, bytes):
        try:
            content = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise QueueJobError("queue job is not UTF-8 JSON") from exc
    if not isinstance(content, str):
        raise QueueJobError("queue job must be UTF-8 JSON")
    try:
        value = json.loads(content)
    except (TypeError, json.JSONDecodeError) as exc:
        raise QueueJobError(
            "queue job must be an immutable JSON envelope; bare names are rejected"
        ) from exc
    if not isinstance(value, Mapping):
        raise QueueJobError("queue job must be a JSON object")
    schema_version = value.get("schema_version", 1)
    if isinstance(schema_version, bool) or schema_version != 1:
        raise QueueJobError("unsupported queue job schema_version")

    required = ("account", "container", "name", "source_alias", "size_bytes")
    missing = [field for field in required if field not in value]
    if missing:
        raise QueueJobError(
            "queue job lacks immutable source fields: " + ", ".join(missing)
        )
    for field_name in ("account", "container", "name", "source_alias"):
        if not isinstance(value[field_name], str):
            raise QueueJobError(f"queue job {field_name} must be a string")
    for field_name in ("etag", "version_id"):
        if field_name in value and not isinstance(value[field_name], str):
            raise QueueJobError(f"queue job {field_name} must be a string")
    if "archive_only" in value and not isinstance(value["archive_only"], bool):
        raise QueueJobError("queue job archive_only must be a boolean")
    if not (
        str(value.get("etag") or "").strip()
        or str(value.get("version_id") or "").strip()
    ):
        raise QueueJobError("queue job requires an ETag or version ID")

    try:
        return QueueJob(
            account=value["account"],
            container=value["container"],
            name=value["name"],
            source_alias=value["source_alias"],
            size_bytes=value["size_bytes"],
            etag=value.get("etag") or "",
            version_id=value.get("version_id") or "",
            uploaded_ms=value.get("uploaded_ms", 0),
            archive_only=value.get("archive_only", False),
        )
    except (TypeError, ValueError) as exc:
        raise QueueJobError(str(exc)) from exc


def _property(value: Any, *names: str) -> Any:
    for name in names:
        if isinstance(value, Mapping) and name in value:
            return value[name]
        result = getattr(value, name, None)
        if result is not None:
            return result
    return None


class VisibilityLease:
    """Renew queue visibility and retain Azure's rotating pop receipt.

    Renewal errors are retained and raised at the next checkpoint, before ACK,
    or when leaving the context.  They are never reduced to log-only warnings.
    Tests and synchronous workers can disable the background thread and drive
    :meth:`renew_if_due` with an injected monotonic clock.
    """

    def __init__(
        self,
        queue_client: Any,
        message: Any,
        *,
        visibility_timeout_s: int,
        renew_interval_s: float | None = None,
        monotonic: Callable[[], float] | None = None,
        background: bool = True,
    ) -> None:
        if visibility_timeout_s <= 0:
            raise ValueError("visibility timeout must be positive")
        if renew_interval_s is None:
            renew_interval_s = min(60.0, max(0.25, visibility_timeout_s / 3))
        if renew_interval_s <= 0 or renew_interval_s > 60:
            raise ValueError("visibility renewal interval must be within 60 seconds")
        if renew_interval_s >= visibility_timeout_s:
            raise ValueError("visibility renewal interval must precede expiration")

        message_id = _property(message, "id", "message_id")
        pop_receipt = _property(message, "pop_receipt")
        if not message_id or not pop_receipt:
            raise ValueError("queue message id and pop receipt are required")
        self._queue = queue_client
        self.message_id = str(message_id)
        self._pop_receipt = str(pop_receipt)
        self.visibility_timeout_s = int(visibility_timeout_s)
        self.renew_interval_s = float(renew_interval_s)
        self._monotonic = monotonic or time.monotonic
        self._background = background
        self._next_renewal = self._monotonic() + self.renew_interval_s
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._renewal_error: BaseException | None = None
        self._entered = False
        self._closed = False
        self._acked = False

    @property
    def pop_receipt(self) -> str:
        with self._lock:
            return self._pop_receipt

    @property
    def acked(self) -> bool:
        return self._acked

    @property
    def renewal_error(self) -> BaseException | None:
        return self._renewal_error

    def __enter__(self) -> "VisibilityLease":
        if self._entered or self._closed:
            raise QueueLeaseError("visibility lease cannot be entered twice")
        self._entered = True
        if self._background:
            self._thread = threading.Thread(
                target=self._renew_loop,
                daemon=True,
                name=f"queue-visibility-{self.message_id}",
            )
            self._thread.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:  # noqa: ANN001
        self.stop()
        renewal = self._renewal_error
        if renewal is None:
            return False
        if isinstance(exc_value, QueueRenewalError) and exc_value.cause is renewal:
            return False
        if exc_value is not None:
            raise QueueLeaseErrors(exc_value, renewal) from exc_value
        raise QueueRenewalError(
            f"visibility renewal failed for {self.message_id}", renewal
        ) from renewal

    def _renew_loop(self) -> None:
        while True:
            remaining = max(0.0, self._next_renewal - self._monotonic())
            if self._stop.wait(remaining):
                return
            try:
                self.renew_if_due()
            except QueueRenewalError:
                self._stop.set()
                return

    def renew_if_due(self, *, force: bool = False) -> bool:
        """Renew once when due and atomically install the new pop receipt."""

        self.raise_if_failed()
        if self._closed:
            raise QueueLeaseError("visibility lease is closed")
        now = self._monotonic()
        if not force and now < self._next_renewal:
            return False
        try:
            with self._lock:
                # Another caller may have renewed while this caller waited.
                now = self._monotonic()
                if not force and now < self._next_renewal:
                    return False
                result = self._queue.update_message(
                    self.message_id,
                    pop_receipt=self._pop_receipt,
                    visibility_timeout=self.visibility_timeout_s,
                )
                receipt = _property(result, "pop_receipt")
                if not receipt:
                    raise QueueLeaseError("visibility renewal returned no pop receipt")
                self._pop_receipt = str(receipt)
                self._next_renewal = now + self.renew_interval_s
                return True
        except Exception as exc:
            if self._renewal_error is None:
                self._renewal_error = exc
            self._stop.set()
            raise QueueRenewalError(
                f"visibility renewal failed for {self.message_id}", exc
            ) from exc

    def raise_if_failed(self) -> None:
        if self._renewal_error is not None:
            raise QueueRenewalError(
                f"visibility renewal failed for {self.message_id}",
                self._renewal_error,
            ) from self._renewal_error

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=min(5.0, self.renew_interval_s + 1.0))
            if thread.is_alive() and self._renewal_error is None:
                self._renewal_error = QueueLeaseError(
                    "visibility renewal thread did not stop"
                )
        self._closed = True

    def ack_when_safe(
        self,
        *,
        ledger_ack_allowed: Callable[[], bool],
        quarantine_verified: Callable[[], bool] | None = None,
    ) -> None:
        """ACK only after a current durable-completion callback permits it.

        A poison path may instead supply a callback that proves the quarantine
        copy and durable quarantine state.  A false/failed callback leaves the
        queue message untouched for retry.
        """

        self.raise_if_failed()
        if not self._entered or self._closed:
            raise QueueLeaseError("queue ACK requires an active visibility context")
        if not callable(ledger_ack_allowed):
            raise TypeError("ledger_ack_allowed must be a callback")
        allowed = bool(ledger_ack_allowed())
        if not allowed and quarantine_verified is not None:
            if not callable(quarantine_verified):
                raise TypeError("quarantine_verified must be a callback")
            allowed = bool(quarantine_verified())
        if not allowed:
            raise QueueAckRefused(
                "queue ACK requires ledger ack_allowed or verified quarantine"
            )

        # Stop renewal first, then delete with the last receipt it produced.
        self.stop()
        self.raise_if_failed()
        with self._lock:
            self._queue.delete_message(
                self.message_id, pop_receipt=self._pop_receipt
            )
        self._acked = True

    def handoff_and_ack(self, durable_send: Callable[[], Any]) -> None:
        """ACK only after an immutable job is durably handed to another queue.

        The destination send runs while visibility renewal remains active.  A
        failed send leaves the source message untouched.  If the send succeeds
        but ownership or deletion later fails, both queues may contain the same
        immutable job; downstream ledger/source leases make that duplicate safe.
        """

        self.raise_if_failed()
        if not self._entered or self._closed:
            raise QueueLeaseError(
                "queue handoff requires an active visibility context"
            )
        if not callable(durable_send):
            raise TypeError("durable_send must be a callback")

        durable_send()
        self.raise_if_failed()

        # Stop renewal only after the destination durability boundary.  Delete
        # with the last receipt exactly as the normal completion ACK does.
        self.stop()
        self.raise_if_failed()
        with self._lock:
            self._queue.delete_message(
                self.message_id, pop_receipt=self._pop_receipt
            )
        self._acked = True


# More explicit alias for callers migrating from the receiver's local class.
QueueMessageLease = VisibilityLease
