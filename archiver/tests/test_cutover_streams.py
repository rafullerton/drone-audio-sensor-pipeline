"""Cutover guard catches unread stream trimming before rollout proceeds."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


_PATH = Path(__file__).parents[1] / "scripts" / "check_cutover_streams.py"
_SPEC = importlib.util.spec_from_file_location("check_cutover_streams", _PATH)
guard = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
sys.modules[_SPEC.name] = guard
_SPEC.loader.exec_module(guard)


class FakeRedis:
    def __init__(self, first="100-0", last="150-0", pending=2,
                 entries=("150-0", "151-0")):
        self.first = first
        self.last = last
        self.pending = pending
        self.entries = list(entries)

    def xinfo_stream(self, _stream):
        return {"length": 10_000, "first-entry": (self.first, {})}

    def xinfo_groups(self, _stream):
        return [{"name": "archiver", "last-delivered-id": self.last,
                 "pending": self.pending}]

    def xrange(self, _stream, min, max, count):
        del count
        return [
            (entry, {}) for entry in self.entries
            if guard._stream_id(entry) >= guard._stream_id(min)
            and (max == "+" or guard._stream_id(entry) <= guard._stream_id(max))
        ]

    def close(self):
        pass


def test_cutover_guard_accepts_retained_last_delivered_boundary():
    status = guard.inspect_stream(FakeRedis(), "audio_bursts_owa", "archiver")
    assert status.length == 10_000
    assert status.first_id == "100-0"
    assert status.last_delivered_id == "150-0"
    assert status.protected_unread_id == "151-0"


def test_cutover_guard_rejects_first_entry_past_last_delivered():
    with pytest.raises(guard.CutoverUnsafe, match="unread entries were trimmed"):
        guard.inspect_stream(
            FakeRedis(first="152-0", last="150-0", entries=("152-0",)),
            "audio_bursts_owa",
            "archiver",
            protected_unread_id="151-0",
        )


def test_cutover_guard_rejects_missing_archiver_group():
    fake = FakeRedis()
    fake.xinfo_groups = lambda _stream: []
    with pytest.raises(guard.CutoverUnsafe, match="consumer group"):
        guard.inspect_stream(fake, "audio_bursts_owa", "archiver")


def test_cutover_guard_rechecks_deadline_and_bounds_redis_io(monkeypatch, tmp_path):
    observed = {}

    def from_url(_url, **kwargs):
        observed.update(kwargs)
        return FakeRedis()

    now = iter((100.0, 106.0))
    monkeypatch.setattr(guard.redis.Redis, "from_url", from_url)
    monkeypatch.setattr(guard.time, "time", lambda: next(now))

    with pytest.raises(guard.CutoverUnsafe, match="deadline expired"):
        guard.main([
            "--redis-url", "redis://example",
            "--deadline-epoch", "105",
            "--state-file", str(tmp_path / "state.json"),
            "audio_bursts_owa",
        ])

    assert observed["socket_connect_timeout"] <= 5.0
    assert observed["socket_timeout"] <= 5.0
