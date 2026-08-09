from __future__ import annotations

from types import SimpleNamespace

import pytest

import gov_receiver.receiver as receiver


class Container:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.deleted: list[str] = []

    def delete_blob(self, name: str, **kwargs) -> None:
        if self.fail:
            raise RuntimeError("transient delete failure")
        self.deleted.append((name, kwargs))


class Queue:
    def __init__(self, *, fail_ack: bool = False) -> None:
        self.deleted: list[object] = []
        self.fail_ack = fail_ack

    def delete_message(self, message) -> None:
        if self.fail_ack:
            raise RuntimeError("queue ACK failed")
        self.deleted.append(message)


class Redis:
    def __init__(self) -> None:
        self.deleted = []

    def delete(self, key) -> None:
        self.deleted.append(key)


class DownloadContainer(Container):
    def __init__(self) -> None:
        super().__init__()
        self.downloaded = []

    def download_blob(self, name, **kwargs):
        self.downloaded.append((name, kwargs))
        return SimpleNamespace(readall=lambda: b"zip")


def test_source_deletion_defaults_fail_closed():
    assert receiver.DEFAULT_SOURCE_DELETE_ENABLED is False


def test_migration_gate_retains_landing_source(monkeypatch):
    container = Container()
    monkeypatch.setattr(receiver, "SOURCE_DELETE_ENABLED", False)

    assert receiver._delete_source(container, "packet.zip")
    assert container.deleted == []


@pytest.mark.parametrize("entrypoint", [
    receiver.poll_blob,
    receiver.dispatch_loop,
    receiver.worker_loop,
])
def test_blob_consume_gate_stops_all_background_entrypoints(
    monkeypatch, entrypoint,
):
    monkeypatch.setattr(receiver, "BLOB_CONSUME_ENABLED", False)
    monkeypatch.setattr(
        receiver,
        "_queue_client",
        lambda: pytest.fail("queue client constructed while consumption disabled"),
    )
    monkeypatch.setattr(
        receiver,
        "ContainerClient",
        lambda *args, **kwargs: pytest.fail(
            "container client constructed while consumption disabled"
        ),
    )

    entrypoint()


def test_blob_consume_gate_stops_already_dispatched_work(monkeypatch):
    queue = Queue()
    monkeypatch.setattr(receiver, "BLOB_CONSUME_ENABLED", False)
    monkeypatch.setattr(
        receiver,
        "handle",
        lambda *_args: pytest.fail("Redis publication ran while disabled"),
    )

    receiver._work_one(
        queue,
        DownloadContainer(),
        SimpleNamespace(
            content='{"blob":"packet.zip","etag":"etag-a"}',
            dequeue_count=1,
        ),
    )

    assert queue.deleted == []


def test_worker_does_not_ack_when_landing_delete_fails(monkeypatch):
    queue = Queue()
    container = Container(fail=True)
    message = SimpleNamespace(
        content='{"blob":"packet.zip","up_ms":1}', dequeue_count=1
    )
    monkeypatch.setattr(receiver, "SOURCE_DELETE_ENABLED", True)
    monkeypatch.setattr(receiver, "BLOB_CONSUME_ENABLED", True)
    monkeypatch.setattr(
        container, "download_blob",
        lambda _name: SimpleNamespace(readall=lambda: b"zip"),
        raising=False,
    )
    monkeypatch.setattr(receiver, "handle", lambda *_args: False)

    receiver._work_one(queue, container, message)

    assert queue.deleted == []


def test_successful_delete_then_ack_releases_exact_generation_marker(monkeypatch):
    queue = Queue()
    container = DownloadContainer()
    redis = Redis()
    message = SimpleNamespace(
        content=(
            '{"blob":"packet.zip","up_ms":1,'
            '"etag":"etag-a","version_id":"version-7"}'
        ),
        dequeue_count=1,
    )
    monkeypatch.setattr(receiver, "BLOB_CONSUME_ENABLED", True)
    monkeypatch.setattr(receiver, "SOURCE_DELETE_ENABLED", True)
    monkeypatch.setattr(receiver, "handle", lambda *_args: False)
    monkeypatch.setattr(receiver, "_r", redis)

    receiver._work_one(queue, container, message)

    source = receiver._msg_blob(message.content)
    assert queue.deleted == [message]
    assert redis.deleted == [source.marker]
    assert container.downloaded[0][1]["etag"] == "etag-a"
    assert container.downloaded[0][1]["version_id"] == "version-7"
    assert container.deleted[0][1]["etag"] == "etag-a"
    assert container.deleted[0][1]["version_id"] == "version-7"


def test_legacy_name_only_message_fences_delete_to_downloaded_generation(
    monkeypatch,
):
    class ReplacedContainer(Container):
        def __init__(self):
            super().__init__()
            self.current_etag = '"generation-a"'
            self.delete_attempts = []

        def download_blob(self, name, **kwargs):
            assert name == "packet.zip"
            assert kwargs == {}
            downloaded_etag = self.current_etag
            return SimpleNamespace(
                properties=SimpleNamespace(
                    etag=downloaded_etag,
                    version_id="version-a",
                ),
                readall=lambda: b"generation-a zip",
            )

        def delete_blob(self, name, **kwargs):
            self.delete_attempts.append((name, kwargs))
            if kwargs.get("etag") != self.current_etag:
                raise receiver.ResourceModifiedError("replacement won")
            pytest.fail("the replacement must not be deleted")

    queue = Queue()
    container = ReplacedContainer()
    message = SimpleNamespace(content="packet.zip", dequeue_count=1)
    monkeypatch.setattr(receiver, "BLOB_CONSUME_ENABLED", True)
    monkeypatch.setattr(receiver, "SOURCE_DELETE_ENABLED", True)

    def replace_after_handling(*_args):
        container.current_etag = '"generation-b"'

    monkeypatch.setattr(receiver, "handle", replace_after_handling)

    receiver._work_one(queue, container, message)

    assert queue.deleted == [message]
    assert container.current_etag == '"generation-b"'
    assert container.delete_attempts == [(
        "packet.zip",
        {
            "etag": '"generation-a"',
            "match_condition": receiver.MatchConditions.IfNotModified,
            "version_id": "version-a",
        },
    )]


def test_retained_source_ack_keeps_generation_marker(monkeypatch):
    queue = Queue()
    container = DownloadContainer()
    redis = Redis()
    message = SimpleNamespace(
        content='{"blob":"packet.zip","up_ms":1,"etag":"etag-a"}',
        dequeue_count=1,
    )
    monkeypatch.setattr(receiver, "BLOB_CONSUME_ENABLED", True)
    monkeypatch.setattr(receiver, "SOURCE_DELETE_ENABLED", False)
    monkeypatch.setattr(receiver, "handle", lambda *_args: False)
    monkeypatch.setattr(receiver, "_r", redis)

    receiver._work_one(queue, container, message)

    assert queue.deleted == [message]
    assert container.deleted == []
    assert redis.deleted == []


def test_replaced_generation_ack_keeps_marker(monkeypatch):
    class ReplacedContainer(DownloadContainer):
        def delete_blob(self, name, **kwargs):
            raise receiver.ResourceModifiedError("replacement won")

    queue = Queue()
    redis = Redis()
    message = SimpleNamespace(
        content='{"blob":"packet.zip","up_ms":1,"etag":"etag-a"}',
        dequeue_count=1,
    )
    monkeypatch.setattr(receiver, "BLOB_CONSUME_ENABLED", True)
    monkeypatch.setattr(receiver, "SOURCE_DELETE_ENABLED", True)
    monkeypatch.setattr(receiver, "handle", lambda *_args: False)
    monkeypatch.setattr(receiver, "_r", redis)

    receiver._work_one(queue, ReplacedContainer(), message)

    assert queue.deleted == [message]
    assert redis.deleted == []


def test_ack_failure_keeps_generation_marker(monkeypatch):
    queue = Queue(fail_ack=True)
    redis = Redis()
    source = receiver._QueuedSource("packet.zip", 1, "etag-a", "")
    monkeypatch.setattr(receiver, "_r", redis)

    with pytest.raises(RuntimeError, match="queue ACK failed"):
        receiver._ack_message(
            queue, object(), source, release_marker=True
        )

    assert redis.deleted == []
