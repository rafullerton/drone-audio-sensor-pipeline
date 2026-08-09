from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import pytest

from blob_finalizer.changefeed import (
    ChangeFeedConfig,
    ChangeFeedConfigurationError,
    ChangeFeedDispatcher,
    DispatchPageResult,
    RedisCursorStore,
    configure_logging,
)
from blob_finalizer.queue import QueueJob, parse_queue_job


NOW_MS = 1_786_192_500_000


def _connection_string(account: str, *, suffix: str = "core.windows.net") -> str:
    return (
        "DefaultEndpointsProtocol=https;"
        f"AccountName={account};"
        "AccountKey=dGVzdC1rZXk=;"
        f"EndpointSuffix={suffix}"
    )


def _config(**overrides) -> ChangeFeedConfig:
    values = {
        "enabled": True,
        "source_alias": "gov-primary",
        "source_account": "govaccount",
        "source_container": "landing",
        "source_connection_string": _connection_string(
            "govaccount", suffix="core.usgovcloudapi.net"
        ),
        "source_account_url": ("https://govaccount.blob.core.usgovcloudapi.net"),
        "queue_connection_string": _connection_string("queueaccount"),
        "queue_name": "finalizer-live",
        "redis_url": "rediss://:secret@redis.example:6380/0",
        "cursor_key": "blob-finalizer:changefeed:gov-primary:v1",
        "lookback_seconds": 1_800,
        "page_size": 100,
        "poll_seconds": 1.0,
    }
    values.update(overrides)
    return ChangeFeedConfig(**values)


def _iso(milliseconds: int) -> str:
    return datetime.fromtimestamp(milliseconds / 1_000, tz=timezone.utc).isoformat()


def _event(
    *,
    name: str = "GE.ABC.Scell.20260809_123456.zip",
    uploaded_ms: int = NOW_MS - 1_000,
    api: str = "PutBlockList",
    event_type: str = "BlobCreated",
    topic_account: str = "govaccount",
    container: str = "landing",
    subject: str | None = None,
    data_updates: dict | None = None,
) -> dict:
    data = {
        "api": api,
        "url": (
            "https://govaccount.blob.core.usgovcloudapi.net/" f"{container}/{name}"
        ),
        "etag": '"etag-7"',
        "blobVersion": "2026-08-09T12:34:56.0000000Z",
        "contentLength": 1234,
    }
    data.update(data_updates or {})
    return {
        "schemaVersion": 3,
        "topic": (
            "/subscriptions/sub/resourceGroups/rg/providers/"
            f"Microsoft.Storage/storageAccounts/{topic_account}"
        ),
        "subject": subject
        or f"/blobServices/default/containers/{container}/blobs/{name}",
        "eventType": event_type,
        "eventTime": _iso(uploaded_ms),
        "id": f"event-{name}",
        "data": data,
    }


class FakePages:
    def __init__(self, events, next_cursor):
        self.events = events
        self.next_cursor = next_cursor
        self.continuation_token = None
        self.yielded = False

    def __iter__(self):
        return self

    def __next__(self):
        if self.yielded:
            raise StopIteration
        self.yielded = True
        self.continuation_token = self.next_cursor
        return iter(self.events)


class FakeListing:
    def __init__(self, feed, events, next_cursor):
        self.feed = feed
        self.events = events
        self.next_cursor = next_cursor

    def by_page(self, continuation_token=None):
        self.feed.continuations.append(continuation_token)
        return FakePages(self.events, self.next_cursor)


class FakeChangeFeed:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []
        self.continuations = []

    def list_changes(self, **kwargs):
        self.calls.append(kwargs)
        if not self.pages:
            return FakeListing(self, None, None)
        events, cursor = self.pages.pop(0)
        if events is None:
            return EmptyListing(self)
        return FakeListing(self, events, cursor)


class EmptyListing:
    def __init__(self, feed):
        self.feed = feed

    def by_page(self, continuation_token=None):
        self.feed.continuations.append(continuation_token)
        return iter(())


class FakeCursor:
    def __init__(self, value=None, calls=None):
        self.value = value
        self.calls = calls if calls is not None else []

    def load(self):
        return self.value

    def commit(self, expected, next_cursor):
        self.calls.append(("commit", expected, next_cursor))
        if self.value not in {expected, next_cursor}:
            return False
        self.value = next_cursor
        return True


class FakeQueue:
    def __init__(self, calls=None, fail_on_call=None):
        self.messages = []
        self.calls = calls if calls is not None else []
        self.fail_on_call = fail_on_call
        self.attempts = 0

    def send_message(self, content):
        self.attempts += 1
        self.calls.append(("send", content))
        if self.fail_on_call == self.attempts:
            self.fail_on_call = None
            raise OSError("queue unavailable")
        self.messages.append(content)


def _dispatcher(feed, queue=None, cursor=None, **config_overrides):
    return ChangeFeedDispatcher(
        _config(**config_overrides),
        change_feed_client=feed,
        queue_client=queue or FakeQueue(),
        cursor_store=cursor or FakeCursor(),
        clock_ms=lambda: NOW_MS,
    )


def test_config_from_env_uses_government_endpoint_and_safe_defaults(monkeypatch):
    values = {
        "FINALIZER_CHANGEFEED_ENABLED": "true",
        "FINALIZER_CHANGEFEED_SOURCE_ALIAS": "gov-primary",
        "FINALIZER_CHANGEFEED_SOURCE_ACCOUNT": "govaccount",
        "FINALIZER_CHANGEFEED_SOURCE_CONTAINER": "landing",
        "FINALIZER_CHANGEFEED_SOURCE_CONNECTION_STRING": _connection_string(
            "govaccount", suffix="core.usgovcloudapi.net"
        ),
        "FINALIZER_CHANGEFEED_QUEUE_CONNECTION_STRING": _connection_string(
            "queueaccount"
        ),
        "FINALIZER_CHANGEFEED_QUEUE_NAME": "finalizer-live",
        "FINALIZER_CHANGEFEED_REDIS_URL": "rediss://redis.example:6380/0",
        "FINALIZER_CHANGEFEED_CURSOR_KEY": "cf:gov:v1",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)

    config = ChangeFeedConfig.from_env()

    assert config.enabled is True
    assert config.source_account_url == (
        "https://govaccount.blob.core.usgovcloudapi.net"
    )
    assert config.lookback_seconds == 1_800
    assert config.page_size == 1_000
    assert config.poll_seconds == 5.0
    assert "AccountKey" not in repr(config)


def test_config_requires_account_keys_and_a_dedicated_queue(monkeypatch):
    monkeypatch.setenv("FINALIZER_CHANGEFEED_ENABLED", "true")
    monkeypatch.setenv("FINALIZER_CHANGEFEED_SOURCE_ALIAS", "gov-primary")
    monkeypatch.setenv("FINALIZER_CHANGEFEED_SOURCE_ACCOUNT", "govaccount")
    monkeypatch.setenv("FINALIZER_CHANGEFEED_SOURCE_CONTAINER", "landing")
    monkeypatch.setenv(
        "FINALIZER_CHANGEFEED_SOURCE_CONNECTION_STRING",
        _connection_string("govaccount"),
    )
    monkeypatch.setenv(
        "FINALIZER_CHANGEFEED_QUEUE_CONNECTION_STRING",
        "AccountName=queueaccount;SharedAccessSignature=do-not-leak",
    )
    monkeypatch.setenv("FINALIZER_CHANGEFEED_QUEUE_NAME", "jobs")
    monkeypatch.setenv("FINALIZER_QUEUE_NAME", "jobs")
    monkeypatch.setenv("FINALIZER_CHANGEFEED_REDIS_URL", "redis://localhost")
    monkeypatch.setenv("FINALIZER_CHANGEFEED_CURSOR_KEY", "cursor")

    with pytest.raises(ChangeFeedConfigurationError, match="distinct") as exc:
        ChangeFeedConfig.from_env()
    assert "do-not-leak" not in str(exc.value)

    monkeypatch.setenv("FINALIZER_CHANGEFEED_QUEUE_NAME", "live-jobs")
    with pytest.raises(ChangeFeedConfigurationError, match="account-key") as exc:
        ChangeFeedConfig.from_env()
    assert "do-not-leak" not in str(exc.value)


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        (
            {
                "source_connection_string": (
                    "AccountName=govaccount;AccountKey=dGVzdA==;"
                    "BlobEndpoint=https://attacker.example"
                ),
                "source_account_url": "https://attacker.example",
            },
            "does not match AccountName",
        ),
        (
            {
                "queue_connection_string": (
                    "AccountName=queueaccount;AccountKey=dGVzdA==;"
                    "QueueEndpoint=https://attacker.example"
                )
            },
            "does not match AccountName",
        ),
    ],
)
def test_account_keys_cannot_be_redirected_to_an_untrusted_endpoint(overrides, match):
    with pytest.raises(ChangeFeedConfigurationError, match=match):
        _config(**overrides)


def test_blob_created_becomes_strict_immutable_queue_job():
    dispatcher = _dispatcher(FakeChangeFeed([]))

    job = dispatcher.event_to_job(_event())

    assert job == QueueJob(
        account="govaccount",
        container="landing",
        name="GE.ABC.Scell.20260809_123456.zip",
        source_alias="gov-primary",
        size_bytes=1234,
        etag='"etag-7"',
        version_id="2026-08-09T12:34:56.0000000Z",
        uploaded_ms=NOW_MS - 1_000,
    )
    assert parse_queue_job(job.to_json()) == job


@pytest.mark.parametrize(
    "event",
    [
        _event(event_type="BlobDeleted"),
        _event(api="PutBlock"),
        _event(topic_account="anotheraccount"),
        _event(container="another-container"),
        _event(name="packet.txt"),
        _event(
            data_updates={
                "url": "https://govaccount.blob.core.windows.net/landing/packet.zip"
            }
        ),
    ],
)
def test_event_filter_is_exact_for_type_api_account_container_and_zip(event):
    assert _dispatcher(FakeChangeFeed([])).event_to_job(event) is None


def test_bootstrap_filters_expired_events_and_commits_after_durable_sends():
    calls = []
    recent = _event(name="recent.zip", uploaded_ms=NOW_MS - 10_000)
    expired = _event(name="expired.zip", uploaded_ms=NOW_MS - 1_800_001)
    filtered = _event(name="not-live.zip", api="PutBlock")
    invalid = _event(
        name="invalid.zip",
        subject="/blobServices/default/containers/landing/blobs/wrong.zip",
    )
    feed = FakeChangeFeed([([expired, filtered, invalid, recent], "cursor-1")])
    queue = FakeQueue(calls)
    cursor = FakeCursor(calls=calls)
    dispatcher = _dispatcher(feed, queue=queue, cursor=cursor)

    result = dispatcher.dispatch_page()

    assert result == DispatchPageResult(
        page_available=True,
        events_seen=4,
        jobs_enqueued=1,
        filtered=1,
        expired=1,
        invalid=1,
        cursor_committed=True,
    )
    assert list(feed.calls[0]) == ["start_time", "results_per_page"]
    assert feed.calls[0]["start_time"] == datetime.fromtimestamp(
        (NOW_MS - 1_800_000) / 1_000, tz=timezone.utc
    )
    assert feed.continuations == [None]
    assert parse_queue_job(queue.messages[0]).name == "recent.zip"
    assert calls[-1] == ("commit", None, "cursor-1")


def test_resumed_stale_cursor_drops_expired_records_from_live_queue():
    feed = FakeChangeFeed([([_event(uploaded_ms=NOW_MS - 1_800_001)], "cursor-2")])
    queue = FakeQueue()
    cursor = FakeCursor("cursor-1")

    result = _dispatcher(feed, queue=queue, cursor=cursor).dispatch_page()

    assert result.expired == 1
    assert result.jobs_enqueued == 0
    assert feed.calls == [{"results_per_page": 100}]
    assert feed.continuations == ["cursor-1"]
    assert cursor.value == "cursor-2"


def test_empty_page_advances_cursor_without_queue_messages():
    feed = FakeChangeFeed([([], "cursor-empty")])
    cursor = FakeCursor()

    result = _dispatcher(feed, cursor=cursor).dispatch_page()

    assert result.page_available is True
    assert result.events_seen == 0
    assert result.cursor_committed is True
    assert cursor.value == "cursor-empty"


def test_queue_failure_never_commits_cursor_and_replay_duplicates_are_safe():
    events = [_event(name="one.zip"), _event(name="two.zip")]
    feed = FakeChangeFeed([(events, "cursor-1"), (events, "cursor-1")])
    queue = FakeQueue(fail_on_call=2)
    cursor = FakeCursor()
    dispatcher = _dispatcher(feed, queue=queue, cursor=cursor)

    with pytest.raises(OSError, match="queue unavailable"):
        dispatcher.dispatch_page()

    assert cursor.value is None
    assert [parse_queue_job(value).name for value in queue.messages] == ["one.zip"]

    result = dispatcher.dispatch_page()

    assert result.jobs_enqueued == 2
    assert cursor.value == "cursor-1"
    assert [parse_queue_job(value).name for value in queue.messages] == [
        "one.zip",
        "one.zip",
        "two.zip",
    ]


class FakeRedis:
    def __init__(self, value=None, result=1):
        self.value = value
        self.result = result
        self.eval_calls = []

    def get(self, key):
        return self.value

    def eval(self, script, key_count, *args):
        self.eval_calls.append((script, key_count, args))
        return self.result


def test_redis_cursor_is_utf8_and_compare_and_set_prevents_regression():
    redis = FakeRedis(b"cursor-1", result=0)
    store = RedisCursorStore(redis, "cf:cursor")

    assert store.load() == "cursor-1"
    assert store.commit("cursor-1", "cursor-2") is False
    _, key_count, args = redis.eval_calls[0]
    assert key_count == 1
    assert args == ("cf:cursor", "cursor-1", "cursor-2")


def test_configure_logging_quiets_azure_sdk_even_at_application_debug(monkeypatch):
    monkeypatch.setenv("FINALIZER_LOG_LEVEL", "DEBUG")
    logging.getLogger("azure").setLevel(logging.DEBUG)

    configure_logging()

    assert logging.getLogger("azure").level == logging.WARNING
