"""ack-after-durable-verdict invariant for the voice sidecar.

The archiver runs VOICE_FAIL_CLOSED, so a burst the gate ACKs without a durable
verdict gets silently stripped at flush with no recovery (acked => out of the
group PEL => never re-scored). These tests pin the contract: an entry is acked
IFF its verdict was written, undecodable bursts ack with an explicit fail-closed
verdict, and transient failures stay pending for the reclaim path.
"""
import asyncio
import os
import sys
import types

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ast_filter import pipeline as P  # noqa: E402
from ast_filter.pipeline import AstFilter, _AUDIO_FIELD  # noqa: E402
from ast_filter.voice import VoiceResult  # noqa: E402


# ---- fakes -------------------------------------------------------------------
class FakePipe:
    def __init__(self, parent):
        self.parent = parent

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def set(self, k, v, ex=None):
        self.parent.pending_sets[k] = v

    def hset(self, *a, **k):
        pass

    def hincrby(self, *a, **k):
        pass

    async def execute(self):
        if self.parent.fail_verdict_write:
            raise RuntimeError("verdict write failed")
        self.parent.sets.update(self.parent.pending_sets)
        self.parent.pending_sets.clear()
        return []


class FakeRedis:
    def __init__(self):
        self.sets = {}            # durable SETs that survived execute()
        self.pending_sets = {}
        self.acked = []           # ids passed to xack
        self.audits = []
        self.fail_verdict_write = False

    def pipeline(self, transaction=False):
        return FakePipe(self)

    async def hset(self, *a, **k):
        pass

    async def hincrby(self, *a, **k):
        pass

    async def xack(self, stream, group, *ids):
        self.acked.extend(ids)

    async def xadd(self, *a, **k):
        self.audits.append((a, k))


class FakeCosmos:
    def __init__(self):
        self.raise_on_write = False

    async def write_voice(self, *a, **k):
        if self.raise_on_write:
            raise RuntimeError("cosmos boom")


def _cfg():
    redis = types.SimpleNamespace(
        verdict_prefix="voice:", verdict_ttl_s=10800, source_stream="audio_bursts",
        group="ast", heartbeat_hash="sensors:audio", heartbeat_count_hash="sensors:audio_count",
        audit_stream="voice_suppressed", audit_maxlen=1000,
    )
    voice = types.SimpleNamespace(threshold=0.5)
    return types.SimpleNamespace(redis=redis, voice=voice)


def _gate(voice_scores, *, cosmos=None):
    """An AstFilter wired with fakes (bypasses __init__/model load)."""
    g = object.__new__(AstFilter)
    g._cfg = _cfg()
    g._r = FakeRedis()
    g._cosmos = cosmos or FakeCosmos()
    g._seen = 0
    g._dropped = 0

    class FakeVoice:
        name = "fake"

        def score_batch(self, batch):
            if voice_scores == "raise":
                raise RuntimeError("model boom")
            return [VoiceResult(voice_score=s) for s in voice_scores]

    g._voice = FakeVoice()
    return g


def _entry(msg_id: bytes, audio: bytes = b"OK", dev: bytes = b"dev1"):
    return (msg_id, {b"device_id": dev, b"codec": b"flac", b"sample_rate": b"8000",
                     _AUDIO_FIELD: audio})


# decode_burst is patched per-test: b"BAD" audio raises, anything else decodes.
def _fake_decode(audio, codec, sr_hint):
    if audio == b"BAD":
        raise ValueError("undecodable")
    return np.zeros(8000, dtype=np.int16), 8000


def run(coro):
    return asyncio.run(coro)


# ---- tests -------------------------------------------------------------------
def test_clean_voice_undecodable_all_acked_with_verdict(monkeypatch):
    monkeypatch.setattr(P, "decode_burst", _fake_decode)
    g = _gate([0.1, 0.9])  # entry a clean, entry b voice; c is undecodable
    entries = [_entry(b"1-0"), _entry(b"1-1"), _entry(b"1-2", audio=b"BAD")]
    run(g._process_entries(entries))
    # every id acked, and every id has a durable verdict
    assert set(g._r.acked) == {b"1-0", b"1-1", b"1-2"}
    assert g._r.sets[b"voice:1-0"].startswith(b"0:")   # clean -> keep
    assert g._r.sets[b"voice:1-1"].startswith(b"1:")   # voice -> strip
    assert g._r.sets[b"voice:1-2"] == b"1:0.0"         # undecodable -> fail-closed


def test_act_exception_not_acked(monkeypatch):
    monkeypatch.setattr(P, "decode_burst", _fake_decode)
    cosmos = FakeCosmos(); cosmos.raise_on_write = True  # voice burst _act will throw
    g = _gate([0.1, 0.9], cosmos=cosmos)
    entries = [_entry(b"2-0"), _entry(b"2-1")]  # 2-0 clean, 2-1 voice (act throws)
    run(g._process_entries(entries))
    assert g._r.acked == [b"2-0"]                # only the clean one acked
    assert b"voice:2-0" in g._r.sets
    assert b"voice:2-1" not in g._r.sets         # no verdict -> stays pending for reclaim


def test_score_batch_failure_acks_nothing_decodable(monkeypatch):
    monkeypatch.setattr(P, "decode_burst", _fake_decode)
    g = _gate("raise")  # whole-batch score throws
    entries = [_entry(b"3-0"), _entry(b"3-1")]
    run(g._process_entries(entries))
    assert g._r.acked == []                       # transient -> nothing acked
    assert g._r.sets == {}


def test_verdict_write_failure_acks_nothing(monkeypatch):
    monkeypatch.setattr(P, "decode_burst", _fake_decode)
    g = _gate([0.1, 0.2])
    g._r.fail_verdict_write = True                # pipe.execute() raises
    entries = [_entry(b"4-0"), _entry(b"4-1")]
    with pytest.raises(RuntimeError):
        run(g._process_entries(entries))
    assert g._r.acked == []                       # ack never reached -> all retried


def test_undecodable_in_failing_batch_still_acks_terminally(monkeypatch):
    # A decode-fail's verdict is computed before scoring, so even if scoring of the
    # decodable bursts fails transiently, the undecodable one acks terminally.
    monkeypatch.setattr(P, "decode_burst", _fake_decode)
    g = _gate("raise")
    entries = [_entry(b"5-0"), _entry(b"5-1", audio=b"BAD")]
    run(g._process_entries(entries))
    assert g._r.acked == [b"5-1"]                 # only the undecodable (terminal) one
    assert g._r.sets[b"voice:5-1"] == b"1:0.0"
