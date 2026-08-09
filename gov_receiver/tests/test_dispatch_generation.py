from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import gov_receiver.receiver as receiver


class _Container:
    def __init__(self, blobs):
        self.blobs = blobs

    def walk_blobs(self, *, delimiter):
        assert delimiter == "/"
        return iter(self.blobs)


class _Redis:
    def __init__(self):
        self.values = set()
        self.deleted = []

    def set(self, key, value, *, nx, ex):
        assert value == b"1"
        assert nx is True
        assert ex == receiver.ENQ_MARK_TTL_S
        if key in self.values:
            return False
        self.values.add(key)
        return True

    def delete(self, key):
        self.deleted.append(key)
        self.values.discard(key)


class _Queue:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.messages = []

    def send_message(self, content):
        if self.fail:
            raise RuntimeError("queue unavailable")
        self.messages.append(content)


def _source(etag='"generation-a"'):
    return receiver._ListedSource(
        name="folder/packet.zip",
        last_modified=datetime(2026, 8, 8, 12, 34, 56, tzinfo=timezone.utc),
        etag=etag,
        version_id="",
    )


def test_listing_preserves_generation_and_has_stable_order():
    newer = SimpleNamespace(
        name="new.zip",
        last_modified=datetime(2026, 8, 8, 12, 35, tzinfo=timezone.utc),
        etag='"new"',
        version_id=None,
    )
    older = SimpleNamespace(
        name="old.zip",
        last_modified=datetime(2026, 8, 8, 12, 34, tzinfo=timezone.utc),
        etag='"old"',
        version_id="version-7",
    )
    ignored = SimpleNamespace(
        name="note.txt", last_modified=None, etag='"txt"', version_id=None,
    )

    listed = receiver._list_root_zips(_Container([newer, ignored, older]))

    assert [(item.name, item.etag, item.version_id) for item in listed] == [
        ("old.zip", '"old"', "version-7"),
        ("new.zip", '"new"', ""),
    ]


def test_dispatch_payload_and_marker_are_generation_specific(monkeypatch):
    redis = _Redis()
    queue = _Queue()
    monkeypatch.setattr(receiver, "_r", redis)

    assert receiver._enqueue_source(queue, _source()) is True
    assert receiver._enqueue_source(queue, _source()) is False
    assert receiver._enqueue_source(queue, _source('"generation-b"')) is True

    assert [json.loads(message) for message in queue.messages] == [
        {
            "blob": "folder/packet.zip",
            "up_ms": 1_786_192_496_000,
            "etag": '"generation-a"',
            "version_id": "",
        },
        {
            "blob": "folder/packet.zip",
            "up_ms": 1_786_192_496_000,
            "etag": '"generation-b"',
            "version_id": "",
        },
    ]
    assert receiver.ENQ_MARK_TTL_S >= 7 * 24 * 60 * 60
    parsed = receiver._msg_blob(queue.messages[0])
    assert (parsed.name, parsed.etag, parsed.version_id) == (
        "folder/packet.zip", '"generation-a"', "",
    )


def test_failed_send_removes_marker_and_mutable_jobs_are_rejected(monkeypatch):
    redis = _Redis()
    monkeypatch.setattr(receiver, "_r", redis)
    source = _source()

    with pytest.raises(RuntimeError, match="queue unavailable"):
        receiver._enqueue_source(_Queue(fail=True), source)

    assert redis.deleted == [receiver._source_marker(source)]
    assert redis.values == set()

    mutable = receiver._ListedSource("packet.zip", None, "", "")
    with pytest.raises(ValueError, match="no ETag or version ID"):
        receiver._enqueue_source(_Queue(), mutable)
