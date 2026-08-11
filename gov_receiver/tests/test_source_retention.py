from __future__ import annotations

from types import SimpleNamespace

import pytest

import gov_receiver.receiver as receiver


@pytest.fixture(autouse=True)
def _no_rebin(monkeypatch):
    """These tests cover the RETENTION contract: download -> handle -> delete -> ack.

    Re-binning moves the zip out of the flat root instead of deleting it, which
    is a different contract with its own test below. The fakes here have no
    blob-client surface for a server-side copy, so leaving re-binning on would
    make every case fail in _rebin rather than exercising what it is testing.
    """
    monkeypatch.setattr(receiver, "REBIN_ENABLED", False)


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
    monkeypatch.setattr(receiver, "handle", lambda *_args, **_kw: False)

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
    monkeypatch.setattr(receiver, "handle", lambda *_args, **_kw: False)
    monkeypatch.setattr(receiver, "_r", redis)

    receiver._work_one(queue, container, message)

    source = receiver._msg_blob(message.content)
    assert queue.deleted == [message]
    assert redis.deleted == [source.marker]
    assert container.downloaded[0][1]["etag"] == "etag-a"
    assert container.downloaded[0][1]["version_id"] == "version-7"
    assert container.deleted[0][1]["etag"] == "etag-a"
    # version_id must NOT accompany the etag: Azure rejects it when deleting the
    # current version (OperationNotAllowedOnRootBlob). The etag alone fences it.
    assert "version_id" not in container.deleted[0][1]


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

    def replace_after_handling(*_args, **_kw):
        container.current_etag = '"generation-b"'

    monkeypatch.setattr(receiver, "handle", replace_after_handling)

    receiver._work_one(queue, container, message)

    assert queue.deleted == [message]
    assert container.current_etag == '"generation-b"'
    # The downloaded generation still fences the delete, but via the ETag alone:
    # pairing it with version_id is rejected as OperationNotAllowedOnRootBlob.
    assert container.delete_attempts == [(
        "packet.zip",
        {
            "etag": '"generation-a"',
            "match_condition": receiver.MatchConditions.IfNotModified,
        },
    )]


def test_delete_uses_version_id_only_when_there_is_no_etag(monkeypatch):
    """version_id is the fallback fence, never a companion to the ETag."""
    monkeypatch.setattr(receiver, "SOURCE_DELETE_ENABLED", True)
    container = Container()

    receiver._delete_source(container, "packet.zip", etag="", version_id="version-7")

    assert container.deleted == [("packet.zip", {"version_id": "version-7"})]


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
    monkeypatch.setattr(receiver, "handle", lambda *_args, **_kw: False)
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
    monkeypatch.setattr(receiver, "handle", lambda *_args, **_kw: False)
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


class _RebinBlobClient:
    def __init__(self, name, size=7, etag='"gen"'):
        self.name = name
        self.url = f"https://acct/inbound/{name}"
        self._props = SimpleNamespace(
            size=size, etag=etag, copy=SimpleNamespace(status="success"))
        self.copied_from = None

    def get_blob_properties(self):
        return self._props

    def start_copy_from_url(self, url):
        self.copied_from = url


class RebinContainer(DownloadContainer):
    """Container that can serve a server-side copy, like the real one."""

    def __init__(self) -> None:
        super().__init__()
        self.clients: dict[str, _RebinBlobClient] = {}

    def get_blob_client(self, name):
        return self.clients.setdefault(name, _RebinBlobClient(name))


def test_worker_rebins_into_dated_sensor_folder_and_retains_it(monkeypatch):
    """The WORKER path must re-bin. Production runs dispatch/worker, not poll --
    putting the move only in the poll path made it dead code on 2026-08-11."""
    monkeypatch.setattr(receiver, "REBIN_ENABLED", True)
    handled = {}
    monkeypatch.setattr(receiver, "handle",
                        lambda *a, **k: handled.update(k) or True)
    deleted: list[str] = []
    monkeypatch.setattr(receiver, "_delete_source",
                        lambda cc, name, **k: deleted.append(name)
                        or receiver._DeleteResult(settle=True, marker_releasable=False))

    cc = RebinContainer()
    qc = Queue()
    name = "GE.EJ0CD.Scell.20260810_193045.zip"
    msg = SimpleNamespace(
        content=__import__("json").dumps(
            {"blob": name, "up_ms": 1, "etag": '"gen"', "version_id": ""}),
        dequeue_count=1,
    )

    receiver._work_one(qc, cc, msg)

    dest = "2026/08/10/19/EJ0CD/" + name
    assert cc.clients[dest].copied_from == cc.clients[name].url   # copied to the bin
    assert deleted == [name]                                      # root copy removed
    assert handled.get("source_blob") == dest                     # binned path carried
    assert qc.deleted == [msg]                                    # message acked


def test_dispatch_loop_deletes_archived_landing_zips(monkeypatch):
    """The drain must run in the loop PRODUCTION uses.

    It originally ran only in poll_blob(), but deployments set RECV_MODE to
    dispatch/worker, so nothing ever consumed the archiver's signal and the
    binned prefix grew without bound while archiving looked healthy. This drives
    one real dispatcher iteration and asserts the blob is gone.
    """
    archived = ["2026/08/11/05/DEV/GE.DEV.Scell.20260811_050000.zip"]

    class Redis:
        def lpop(self, key):
            return archived.pop(0).encode() if archived else None

    container = Container()
    monkeypatch.setattr(receiver, "BLOB_CONSUME_ENABLED", True)
    monkeypatch.setattr(receiver, "_r", Redis())
    monkeypatch.setattr(receiver, "_queue_client", lambda: SimpleNamespace(
        get_queue_properties=lambda: SimpleNamespace(approximate_message_count=0)))
    monkeypatch.setattr(receiver, "ContainerClient",
                        lambda *a, **k: container)
    monkeypatch.setattr(receiver, "_list_root_zips", lambda cc: [])
    monkeypatch.setattr(receiver, "_stat", lambda *a, **k: None)
    # Run exactly one iteration: the loop exits as soon as the stop flag is set.
    receiver._stop_poll.clear()
    original_wait = receiver._stop_poll.wait
    monkeypatch.setattr(receiver._stop_poll, "wait",
                        lambda *a, **k: receiver._stop_poll.set())

    try:
        receiver.dispatch_loop()
    finally:
        monkeypatch.setattr(receiver._stop_poll, "wait", original_wait)
        receiver._stop_poll.clear()

    assert [name for name, *_ in container.deleted] == [
        "2026/08/11/05/DEV/GE.DEV.Scell.20260811_050000.zip"]
