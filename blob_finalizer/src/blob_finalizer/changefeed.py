"""Low-latency Azure Blob Change Feed to live-finalizer queue dispatcher.

The reconciler remains the authoritative archive catch-up path.  This role is
the complementary live path: it reads the account's immutable change feed,
accepts only committed ZIP creations in one configured landing container, and
emits the same strict :class:`~blob_finalizer.queue.QueueJob` identity to a
dedicated live queue.

The Change Feed cursor is an opaque SDK value.  It is committed to Redis only
after every eligible event in a page has been durably accepted by Azure
Storage Queue.  A crash or queue failure therefore replays some jobs instead
of skipping a source generation; the finalizer ledger makes that replay safe.
"""

from __future__ import annotations

import logging
import os
import re
import signal
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from urllib.parse import unquote, urlsplit

from .queue import QueueJob


log = logging.getLogger("blob_finalizer.changefeed")

_ACCOUNT_RE = re.compile(r"^[a-z0-9]{3,24}$")
_CONTAINER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])?$")
_QUEUE_RE = _CONTAINER_RE
_COMMITTED_BLOB_APIS = frozenset(
    {
        "CopyBlob",
        "FlushWithClose",
        "PutBlob",
        "PutBlobFromUrl",
        "PutBlockList",
        "SftpCommit",
    }
)


class ChangeFeedConfigurationError(ValueError):
    """The live dispatcher cannot establish its trusted source boundary."""


class ChangeFeedDispatchError(RuntimeError):
    """A page could not be dispatched without risking cursor data loss."""


class ChangeFeedEventError(ValueError):
    """A candidate source event cannot form a strict immutable queue job."""


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "true" if default else "false").strip().lower()
    if raw in {"1", "true", "yes"}:
        return True
    if raw in {"0", "false", "no"}:
        return False
    raise ChangeFeedConfigurationError(f"{name} must be true/false, 1/0, or yes/no")


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ChangeFeedConfigurationError(f"{name} is required")
    return value


def _positive_int(name: str, default: int, *, maximum: int | None = None) -> int:
    raw = os.environ.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ChangeFeedConfigurationError(f"{name} must be an integer") from exc
    if value < 1 or (maximum is not None and value > maximum):
        suffix = f" between 1 and {maximum}" if maximum is not None else " positive"
        raise ChangeFeedConfigurationError(f"{name} must be{suffix}")
    return value


def _positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name, str(default)).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ChangeFeedConfigurationError(f"{name} must be numeric") from exc
    if value <= 0 or value != value or value == float("inf"):
        raise ChangeFeedConfigurationError(f"{name} must be a finite positive number")
    return value


def _connection_components(name: str, value: str) -> dict[str, str]:
    """Validate shared-key auth without ever including a secret in an error."""

    message = f"{name} must be an Azure Storage account-key connection string"
    if not isinstance(value, str) or not value.strip():
        raise ChangeFeedConfigurationError(message)
    components: dict[str, str] = {}
    for raw_component in value.strip().split(";"):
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
            raise ChangeFeedConfigurationError(message)
        components[normalized_key] = component_value.strip()
    if (
        not components.get("accountname")
        or not components.get("accountkey")
        or "sharedaccesssignature" in components
        or "usedevelopmentstorage" in components
    ):
        raise ChangeFeedConfigurationError(message)
    return components


def _validate_service_endpoint(
    name: str, endpoint: str, *, account: str, service: str,
) -> str:
    """Reject credential-bearing connection strings aimed at another host."""

    parsed = urlsplit(endpoint)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise ChangeFeedConfigurationError(f"{name} has an invalid {service} endpoint")
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and hostname not in {"localhost", "127.0.0.1"}:
        raise ChangeFeedConfigurationError(f"{name} {service} endpoint must use HTTPS")
    if hostname in {"localhost", "127.0.0.1"}:
        path_parts = [unquote(part) for part in parsed.path.split("/") if part]
        if not path_parts or path_parts[-1].lower() != account.lower():
            raise ChangeFeedConfigurationError(
                f"{name} local {service} endpoint path must end with AccountName"
            )
    else:
        labels = hostname.split(".")
        if labels[0] != account.lower() or service.lower() not in labels[1:]:
            raise ChangeFeedConfigurationError(
                f"{name} {service} endpoint does not match AccountName"
            )
    return endpoint.rstrip("/")


def _source_account_url(
    name: str, connection_string: str, expected_account: str
) -> str:
    components = _connection_components(name, connection_string)
    if components["accountname"].lower() != expected_account.lower():
        raise ChangeFeedConfigurationError(
            f"{name} AccountName does not match FINALIZER_CHANGEFEED_SOURCE_ACCOUNT"
        )

    endpoint = components.get("blobendpoint")
    if not endpoint:
        protocol = components.get("defaultendpointsprotocol", "https").lower()
        suffix = components.get("endpointsuffix", "core.windows.net").strip(".")
        if protocol not in {"https", "http"} or not suffix or "/" in suffix:
            raise ChangeFeedConfigurationError(f"{name} has an invalid Blob endpoint")
        endpoint = f"{protocol}://{expected_account}.blob.{suffix}"

    return _validate_service_endpoint(
        name, endpoint, account=expected_account, service="blob",
    )


def _queue_account_url(name: str, components: Mapping[str, str]) -> str:
    account = components["accountname"]
    endpoint = components.get("queueendpoint")
    if not endpoint:
        protocol = components.get("defaultendpointsprotocol", "https").lower()
        suffix = components.get("endpointsuffix", "core.windows.net").strip(".")
        if protocol not in {"https", "http"} or not suffix or "/" in suffix:
            raise ChangeFeedConfigurationError(f"{name} has an invalid queue endpoint")
        endpoint = f"{protocol}://{account}.queue.{suffix}"
    return _validate_service_endpoint(name, endpoint, account=account, service="queue",)


@dataclass(frozen=True)
class ChangeFeedConfig:
    """Explicit configuration for one account-key source and one live queue."""

    enabled: bool = False
    source_alias: str = ""
    source_account: str = ""
    source_container: str = ""
    source_connection_string: str = field(default="", repr=False)
    source_account_url: str = ""
    queue_connection_string: str = field(default="", repr=False)
    queue_name: str = ""
    redis_url: str = field(default="", repr=False)
    cursor_key: str = ""
    lookback_seconds: int = 1_800
    page_size: int = 1_000
    poll_seconds: float = 5.0

    def __post_init__(self) -> None:
        if not self.enabled:
            return
        for name in (
            "source_alias",
            "source_account",
            "source_container",
            "source_connection_string",
            "source_account_url",
            "queue_connection_string",
            "queue_name",
            "redis_url",
            "cursor_key",
        ):
            if (
                not isinstance(getattr(self, name), str)
                or not getattr(self, name).strip()
            ):
                raise ChangeFeedConfigurationError(f"change feed {name} is required")
        if not _ACCOUNT_RE.fullmatch(self.source_account):
            raise ChangeFeedConfigurationError("change feed source_account is invalid")
        if not _CONTAINER_RE.fullmatch(self.source_container):
            raise ChangeFeedConfigurationError(
                "change feed source_container is invalid"
            )
        if not _QUEUE_RE.fullmatch(self.queue_name):
            raise ChangeFeedConfigurationError("change feed queue_name is invalid")
        if any(character.isspace() for character in self.source_alias):
            raise ChangeFeedConfigurationError(
                "change feed source_alias must not contain whitespace"
            )
        if any(character.isspace() for character in self.cursor_key):
            raise ChangeFeedConfigurationError(
                "change feed cursor_key must not contain whitespace"
            )
        if not 1 <= self.page_size <= 5_000:
            raise ChangeFeedConfigurationError(
                "change feed page_size must be between 1 and 5000"
            )
        if self.lookback_seconds < 1 or self.poll_seconds <= 0:
            raise ChangeFeedConfigurationError(
                "change feed lookback and poll intervals must be positive"
            )

        expected_source_url = _source_account_url(
            "FINALIZER_CHANGEFEED_SOURCE_CONNECTION_STRING",
            self.source_connection_string,
            self.source_account,
        )
        if self.source_account_url.rstrip("/") != expected_source_url:
            raise ChangeFeedConfigurationError(
                "change feed source_account_url does not match its connection string"
            )
        queue_components = _connection_components(
            "FINALIZER_CHANGEFEED_QUEUE_CONNECTION_STRING",
            self.queue_connection_string,
        )
        _queue_account_url(
            "FINALIZER_CHANGEFEED_QUEUE_CONNECTION_STRING", queue_components
        )
        parsed = urlsplit(self.source_account_url)
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ChangeFeedConfigurationError(
                "change feed source_account_url is invalid"
            )

    @classmethod
    def from_env(cls) -> "ChangeFeedConfig":
        enabled = _env_bool("FINALIZER_CHANGEFEED_ENABLED", False)
        if not enabled:
            return cls(enabled=False)

        source_account = _required_env("FINALIZER_CHANGEFEED_SOURCE_ACCOUNT").lower()
        source_connection = _required_env(
            "FINALIZER_CHANGEFEED_SOURCE_CONNECTION_STRING"
        )
        account_url = _source_account_url(
            "FINALIZER_CHANGEFEED_SOURCE_CONNECTION_STRING",
            source_connection,
            source_account,
        )
        queue_name = _required_env("FINALIZER_CHANGEFEED_QUEUE_NAME").lower()
        backlog_queue = os.environ.get("FINALIZER_QUEUE_NAME", "").strip().lower()
        if backlog_queue and backlog_queue == queue_name:
            raise ChangeFeedConfigurationError(
                "the Change Feed live queue must be distinct from FINALIZER_QUEUE_NAME"
            )
        return cls(
            enabled=True,
            source_alias=_required_env("FINALIZER_CHANGEFEED_SOURCE_ALIAS"),
            source_account=source_account,
            source_container=_required_env(
                "FINALIZER_CHANGEFEED_SOURCE_CONTAINER"
            ).lower(),
            source_connection_string=source_connection,
            source_account_url=account_url,
            queue_connection_string=_required_env(
                "FINALIZER_CHANGEFEED_QUEUE_CONNECTION_STRING"
            ),
            queue_name=queue_name,
            redis_url=_required_env("FINALIZER_CHANGEFEED_REDIS_URL"),
            cursor_key=_required_env("FINALIZER_CHANGEFEED_CURSOR_KEY"),
            lookback_seconds=_positive_int("FINALIZER_CHANGEFEED_LOOKBACK_S", 1_800),
            page_size=_positive_int(
                "FINALIZER_CHANGEFEED_PAGE_SIZE", 1_000, maximum=5_000
            ),
            poll_seconds=_positive_float("FINALIZER_CHANGEFEED_POLL_S", 5.0),
        )


class RedisCursorStore:
    """Opaque cursor storage with compare-and-set protection against regression."""

    _COMMIT_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if current == ARGV[2] then
  return 2
end
if ARGV[1] == '' then
  if current ~= false then
    return 0
  end
elseif current ~= ARGV[1] then
  return 0
end
redis.call('SET', KEYS[1], ARGV[2])
return 1
"""

    def __init__(self, redis_client: Any, key: str) -> None:
        if not key or any(character.isspace() for character in key):
            raise ValueError("change feed Redis cursor key is invalid")
        self.redis = redis_client
        self.key = key

    def load(self) -> str | None:
        value = self.redis.get(self.key)
        if value is None:
            return None
        if isinstance(value, bytes):
            try:
                value = value.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ChangeFeedDispatchError(
                    "stored Change Feed cursor is not UTF-8"
                ) from exc
        if not isinstance(value, str) or not value:
            raise ChangeFeedDispatchError("stored Change Feed cursor is invalid")
        return value

    def commit(self, expected: str | None, next_cursor: str) -> bool:
        if not isinstance(next_cursor, str) or not next_cursor:
            raise ChangeFeedDispatchError("Change Feed returned an invalid cursor")
        result = self.redis.eval(
            self._COMMIT_SCRIPT, 1, self.key, expected or "", next_cursor,
        )
        if result not in {0, 1, 2}:
            raise ChangeFeedDispatchError("Redis returned an invalid cursor CAS result")
        return result in {1, 2}


@dataclass(frozen=True)
class DispatchPageResult:
    page_available: bool
    events_seen: int = 0
    jobs_enqueued: int = 0
    filtered: int = 0
    expired: int = 0
    invalid: int = 0
    cursor_committed: bool = False


def _mapping_value(value: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in value:
            return value[name]
    return None


def _event_time_ms(value: Any) -> int:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ChangeFeedEventError("BlobCreated eventTime is invalid") from exc
    else:
        raise ChangeFeedEventError("BlobCreated eventTime is required")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ChangeFeedEventError("BlobCreated eventTime must include a timezone")
    result = int(parsed.astimezone(timezone.utc).timestamp() * 1_000)
    if result < 0:
        raise ChangeFeedEventError("BlobCreated eventTime predates the epoch")
    return result


class ChangeFeedDispatcher:
    """Dispatch at most one SDK page per call, with at-least-once delivery."""

    def __init__(
        self,
        config: ChangeFeedConfig,
        *,
        change_feed_client: Any,
        queue_client: Any,
        cursor_store: RedisCursorStore | Any,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if not config.enabled:
            raise ChangeFeedConfigurationError(
                "an enabled configuration is required to construct the dispatcher"
            )
        self.config = config
        self.change_feed = change_feed_client
        self.queue = queue_client
        self.cursor_store = cursor_store
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)

        base = urlsplit(config.source_account_url)
        self._source_scheme = base.scheme.lower()
        self._source_netloc = base.netloc.lower()
        self._source_base_parts = [
            unquote(part) for part in base.path.split("/") if part
        ]

    def _trusted_topic(self, value: Any) -> bool:
        if not isinstance(value, str) or "?" in value or "#" in value:
            return False
        parts = [part for part in value.split("/") if part]
        return (
            len(parts) >= 2
            and parts[-2].lower() == "storageaccounts"
            and parts[-1].lower() == self.config.source_account.lower()
        )

    def _blob_name(self, value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() != self._source_scheme
            or parsed.netloc.lower() != self._source_netloc
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            return None
        parts = [unquote(part) for part in parsed.path.split("/")]
        while parts and not parts[0]:
            parts.pop(0)
        prefix = [*self._source_base_parts, self.config.source_container]
        if parts[: len(prefix)] != prefix or len(parts) <= len(prefix):
            return None
        name = "/".join(parts[len(prefix) :])
        if (
            not name
            or name.startswith("/")
            or "?" in name
            or "#" in name
            or "://" in name
            or any(ord(character) < 32 for character in name)
        ):
            return None
        return name

    def event_to_job(self, event: Any) -> QueueJob | None:
        """Return a strict job for an eligible event; filter all other changes."""

        if not isinstance(event, Mapping):
            return None
        if event.get("eventType") != "BlobCreated":
            return None
        if not self._trusted_topic(event.get("topic")):
            return None
        data = event.get("data")
        if not isinstance(data, Mapping):
            raise ChangeFeedEventError("BlobCreated data must be an object")
        if data.get("api") not in _COMMITTED_BLOB_APIS:
            return None

        name = self._blob_name(data.get("url"))
        if name is None or not name.lower().endswith(".zip"):
            return None
        expected_subject = (
            f"/blobServices/default/containers/{self.config.source_container}"
            f"/blobs/{name}"
        )
        subject = event.get("subject")
        if not isinstance(subject, str) or unquote(subject) != expected_subject:
            raise ChangeFeedEventError("BlobCreated subject and data.url disagree")

        etag = _mapping_value(data, "etag", "eTag")
        version_id = _mapping_value(data, "blobVersion", "versionId", "version_id")
        size = _mapping_value(data, "contentLength", "content_length")
        if etag is None:
            etag = ""
        if version_id is None:
            version_id = ""
        if not isinstance(etag, str) or not isinstance(version_id, str):
            raise ChangeFeedEventError("BlobCreated generation fields must be strings")
        if not etag.strip() and not version_id.strip():
            raise ChangeFeedEventError(
                "BlobCreated event requires an ETag or Blob version"
            )
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ChangeFeedEventError(
                "BlobCreated contentLength must be a non-negative integer"
            )
        try:
            return QueueJob(
                account=self.config.source_account,
                container=self.config.source_container,
                name=name,
                source_alias=self.config.source_alias,
                size_bytes=size,
                etag=etag,
                version_id=version_id,
                uploaded_ms=_event_time_ms(event.get("eventTime")),
            )
        except ValueError as exc:
            raise ChangeFeedEventError(str(exc)) from exc

    def dispatch_page(self) -> DispatchPageResult:
        """Dispatch one page and checkpoint it only after every send succeeds."""

        expected_cursor = self.cursor_store.load()
        # The dedicated queue is a priority lane, not an archival backlog.
        # Apply the same maximum age when resuming a stale cursor so historical
        # reconciliation, rather than live workers, owns expired generations.
        live_cutoff_ms = self._clock_ms() - self.config.lookback_seconds * 1_000
        if expected_cursor is None:
            start_time = datetime.fromtimestamp(live_cutoff_ms / 1_000, tz=timezone.utc)
            listing = self.change_feed.list_changes(
                start_time=start_time, results_per_page=self.config.page_size,
            )
            pages = listing.by_page()
        else:
            listing = self.change_feed.list_changes(
                results_per_page=self.config.page_size
            )
            pages = listing.by_page(continuation_token=expected_cursor)

        try:
            page = next(pages)
        except StopIteration:
            return DispatchPageResult(page_available=False)

        next_cursor = getattr(pages, "continuation_token", None)
        if not isinstance(next_cursor, str) or not next_cursor:
            raise ChangeFeedDispatchError(
                "Change Feed page did not return a continuation cursor"
            )
        if next_cursor == expected_cursor:
            raise ChangeFeedDispatchError(
                "Change Feed page did not advance its continuation cursor"
            )

        seen = enqueued = filtered = expired = invalid = 0
        for event in page:
            seen += 1
            if seen > self.config.page_size:
                raise ChangeFeedDispatchError(
                    "Change Feed page exceeded its configured size bound"
                )
            try:
                job = self.event_to_job(event)
            except ChangeFeedEventError as exc:
                invalid += 1
                event_id = event.get("id") if isinstance(event, Mapping) else None
                safe_id = " ".join(str(event_id or "unknown").split())[:128]
                log.warning("skipping invalid Change Feed event %s: %s", safe_id, exc)
                continue
            if job is None:
                filtered += 1
                continue
            if job.uploaded_ms < live_cutoff_ms:
                expired += 1
                continue
            # send_message returning normally is the Azure Queue durability
            # boundary. No cursor mutation has occurred if this raises.
            self.queue.send_message(job.to_json())
            enqueued += 1

        committed = self.cursor_store.commit(expected_cursor, next_cursor)
        result = DispatchPageResult(
            page_available=True,
            events_seen=seen,
            jobs_enqueued=enqueued,
            filtered=filtered,
            expired=expired,
            invalid=invalid,
            cursor_committed=committed,
        )
        log.info(
            "Change Feed page dispatched events=%d enqueued=%d filtered=%d "
            "expired=%d invalid=%d cursor_committed=%s",
            seen,
            enqueued,
            filtered,
            expired,
            invalid,
            committed,
        )
        return result

    def run_forever(self, *, stop: threading.Event | None = None) -> None:
        """Drain available pages and poll indefinitely, with bounded backoff."""

        stop = stop or threading.Event()
        consecutive_errors = 0
        while not stop.is_set():
            try:
                result = self.dispatch_page()
            except Exception:
                consecutive_errors += 1
                delay = min(
                    60.0,
                    self.config.poll_seconds * (2 ** min(consecutive_errors - 1, 6)),
                )
                log.exception(
                    "Change Feed dispatch failed; cursor remains replayable; "
                    "retrying in %.1fs",
                    delay,
                )
                stop.wait(delay)
                continue
            consecutive_errors = 0
            if not result.page_available:
                stop.wait(self.config.poll_seconds)


class _DisabledDispatcher:
    def run_forever(self, *, stop: threading.Event | None = None) -> None:
        del stop
        log.info("Blob Change Feed dispatcher disabled")


def build_dispatcher_from_env() -> ChangeFeedDispatcher | _DisabledDispatcher:
    """Build account-key SDK clients without mutating source or queue state."""

    config = ChangeFeedConfig.from_env()
    if not config.enabled:
        return _DisabledDispatcher()

    # Lazy imports keep pure parsing/configuration tests independent from the
    # beta SDK while the production image pins the reviewed package version.
    import redis
    from azure.storage.blob.changefeed import ChangeFeedClient
    from azure.storage.queue import QueueClient

    change_feed = ChangeFeedClient.from_connection_string(
        config.source_connection_string
    )
    queue = QueueClient.from_connection_string(
        config.queue_connection_string, queue_name=config.queue_name,
    )
    redis_client = redis.Redis.from_url(config.redis_url, decode_responses=False)
    return ChangeFeedDispatcher(
        config,
        change_feed_client=change_feed,
        queue_client=queue,
        cursor_store=RedisCursorStore(redis_client, config.cursor_key),
    )


def configure_logging() -> None:
    logging.basicConfig(
        level=os.environ.get("FINALIZER_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # Azure HTTP policies are verbose at INFO and can expose request metadata.
    # Keep the SDK quiet even when application logging is intentionally DEBUG.
    logging.getLogger("azure").setLevel(logging.WARNING)


def main() -> None:
    configure_logging()
    dispatcher = build_dispatcher_from_env()
    stop = threading.Event()

    def request_stop(_signum: int, _frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    dispatcher.run_forever(stop=stop)


if __name__ == "__main__":
    main()
