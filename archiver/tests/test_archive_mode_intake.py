import asyncio
from types import SimpleNamespace

import archiver.main as main_module
from archiver.main import Archiver
from archiver.packager import Burst


class _Blob:
    def __init__(self):
        self.writes = 0

    def write_outbox(self, **_kwargs):
        self.writes += 1
        return "outbox/one.flac"


class _Consumer:
    def __init__(self):
        self.acked = []

    async def ack(self, ids, stream_key=""):
        self.acked.append((stream_key, list(ids)))

    async def record_durability_receipt(self, *_args, **_kwargs):
        raise AssertionError("blob_source skip must not create stream receipts")


class _Batcher:
    def __init__(self):
        self.added = []

    def window_for(self, _captured_ms):
        return 900

    def add(self, burst, msg_id, *, window_seconds=None):
        self.added.append((burst, msg_id, window_seconds))


class _Publisher:
    def __init__(self):
        self.calls = 0

    def resolve_partition_window(self, *, proposed_window, **_kwargs):
        self.calls += 1
        return proposed_window


def _archiver(*, enabled=True, aliases=frozenset({"gov-primary"})):
    instance = Archiver.__new__(Archiver)
    instance._cfg = SimpleNamespace(
        blob_source_skip_enabled=enabled,
        blob_source_allowlist=aliases,
        redis=SimpleNamespace(stream_key="audio_bursts_owa"),
    )
    instance._outbox = True
    instance._persist_sem = asyncio.Semaphore(1)
    instance._receipt_prefix = "archive:durable:"
    instance._receipt_ttl = 7200
    instance._outbox_retry = {}
    instance._partition_windows = {}
    instance._blob = _Blob()
    instance._publisher = _Publisher()
    instance._consumer = _Consumer()
    instance._batcher = _Batcher()
    return instance


def _burst(**changes):
    values = {
        "device_id": "DEV",
        "origin": "gov",
        "seq": 1,
        "captured_ms": 1_000,
        "sample_rate": 8_000,
        "site": "Jordan",
        "flac": b"flac",
        "src_stream": "audio_bursts_owa",
        "archive_mode": "blob_source",
        "source_alias": "gov-primary",
        "source_id": 'govinbound/inbound/a.zip@"etag"',
        "source_sha256": "a" * 64,
    }
    values.update(changes)
    return Burst(**values)


def test_allowlisted_blob_source_is_acked_without_outbox_or_bucket():
    archiver = _archiver()

    asyncio.run(archiver._intake([(b"1-0", _burst())], frozenset({"sim"})))

    assert archiver._consumer.acked == [("audio_bursts_owa", [b"1-0"])]
    assert archiver._blob.writes == 0
    assert archiver._batcher.added == []


def test_disabled_or_malformed_blob_source_takes_stream_outbox_path():
    for archiver, burst in (
        (_archiver(enabled=False), _burst()),
        (_archiver(), _burst(source_alias="not-allowlisted")),
        (_archiver(), _burst(source_sha256="bad")),
        (_archiver(), _burst(archive_mode="unknown")),
    ):
        asyncio.run(archiver._intake([(b"1-0", burst)], frozenset({"sim"})))
        assert archiver._blob.writes == 1
        assert len(archiver._batcher.added) == 1
        assert archiver._consumer.acked == [
            ("audio_bursts_owa", [b"1-0"])
        ]


def test_partition_winner_cache_is_bounded_and_safely_reresolves(monkeypatch):
    monkeypatch.setattr(main_module, "_PARTITION_WINDOW_CACHE_MAX", 2)
    archiver = _archiver()

    for device_id in ("A", "B", "C"):
        asyncio.run(archiver._archive_window(_burst(device_id=device_id)))

    assert len(archiver._partition_windows) == 2
    assert ("gov", "A", "1970/01/01/00") not in archiver._partition_windows
    assert archiver._publisher.calls == 3

    asyncio.run(archiver._archive_window(_burst(device_id="A")))
    assert len(archiver._partition_windows) == 2
    assert archiver._publisher.calls == 4
