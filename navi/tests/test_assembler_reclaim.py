"""Reclaim of orphaned PEL entries in the Navi assembler.

Live 2026-08-19 the `navi-assembler` group held 68 entries, oldest 198 h, every
one `times_delivered=1` — the signature of NOTHING reclaiming (a working sweep
increments that counter). `xreadgroup(..., ">")` only serves NEW entries, so an
entry delivered but unacked when a pod is killed mid-batch is orphaned forever.
The audio was archived by the archiver's own group but never reached Navi.

⚠ Redis in Azure Gov is **6.0.14**: no XAUTOCLAIM (6.2+), and 6.0 does NOT
auto-purge PEL refs to trimmed entries. These tests pin the explicit
XPENDING -> XCLAIM behaviour that has to stand in for it.
"""

from navi.assembler import _reclaim


class FakeRedis:
    """Minimal stand-in recording what the sweep actually did."""

    def __init__(self, pending, claim_result=None, fail=None):
        self._pending = list(pending)
        self._claim_result = claim_result if claim_result is not None else []
        self._fail = fail or {}
        self.claimed_ids = []
        self.acked = []
        self.xpending_calls = 0

    def xpending_range(self, stream, group, min, max, count):
        if "xpending" in self._fail:
            raise self._fail["xpending"]
        self.xpending_calls += 1
        # one page, then empty — the helper also stops on the live boundary
        return self._pending if self.xpending_calls == 1 else []

    def xclaim(self, stream, group, consumer, idle, ids):
        if "xclaim" in self._fail:
            raise self._fail["xclaim"]
        self.claimed_ids.extend(ids)
        return self._claim_result

    def xack(self, stream, group, *ids):
        self.acked.extend(ids)


def _p(mid, idle):
    return {"message_id": mid, "time_since_delivered": idle}


def test_recent_pending_are_left_for_their_live_consumer():
    """A consumer mid-batch must not have its work stolen."""
    r = FakeRedis([_p(b"1-0", 1_000), _p(b"2-0", 5_000)])
    assert _reclaim(r, "s", "g", "c", idle_ms=300_000) == []
    assert r.claimed_ids == [] and r.acked == []


def test_an_orphan_past_the_idle_threshold_is_reclaimed_for_reprocessing():
    r = FakeRedis([_p(b"5-0", 900_000)], claim_result=[(b"5-0", {b"device_id": b"EJ0B8"})])
    out = _reclaim(r, "s", "g", "c", idle_ms=300_000)
    assert out == [(b"5-0", {b"device_id": b"EJ0B8"})]
    assert r.claimed_ids == [b"5-0"]
    assert r.acked == []            # caller's handle() acks after processing


def test_a_trimmed_entry_is_acked_to_clear_its_dangling_ref():
    """THE 198-HOUR CASE. The stream trimmed the data long ago, so XCLAIM returns
    (None, None); on Redis 6.0 nothing else will ever remove that PEL ref."""
    r = FakeRedis([_p(b"9-0", 700_000_000)], claim_result=[(None, None)])
    out = _reclaim(r, "s", "g", "c", idle_ms=300_000)
    assert out == []                       # nothing to reprocess — the audio is gone
    assert r.acked == [b"9-0"]             # but the PEL ref IS cleared


def test_a_mixed_page_reclaims_live_data_and_purges_the_dead():
    r = FakeRedis(
        [_p(b"1-0", 900_000), _p(b"2-0", 900_000)],
        claim_result=[(b"1-0", {b"device_id": b"EJ0F7"}), (None, None)],
    )
    out = _reclaim(r, "s", "g", "c", idle_ms=300_000)
    assert [i for i, _ in out] == [b"1-0"]
    assert r.acked == [b"2-0"]             # only the trimmed one is purged


def test_the_live_boundary_stops_the_sweep():
    """Old entries are reclaimed; the recent one ends the scan rather than
    looping the whole PEL every pass."""
    r = FakeRedis(
        [_p(b"1-0", 900_000), _p(b"2-0", 1_000)],
        claim_result=[(b"1-0", {b"device_id": b"EJ0B8"})],
    )
    out = _reclaim(r, "s", "g", "c", idle_ms=300_000)
    assert [i for i, _ in out] == [b"1-0"]
    assert b"2-0" not in r.claimed_ids
    assert r.xpending_calls == 1           # did not page again


def test_an_empty_pel_is_a_no_op():
    r = FakeRedis([])
    assert _reclaim(r, "s", "g", "c", idle_ms=300_000) == []
    assert r.claimed_ids == [] and r.acked == []


def test_a_redis_failure_never_takes_the_assembler_down():
    """The sweep is maintenance; the live loop must keep running regardless."""
    r = FakeRedis([_p(b"1-0", 900_000)], fail={"xpending": RuntimeError("boom")})
    assert _reclaim(r, "s", "g", "c", idle_ms=300_000) == []
    r2 = FakeRedis([_p(b"1-0", 900_000)], fail={"xclaim": RuntimeError("boom")})
    assert _reclaim(r2, "s", "g", "c", idle_ms=300_000) == []


class StickyFakeRedis(FakeRedis):
    """Models what real Redis actually does: XCLAIM REASSIGNS, it does not ack, so
    the entry stays pending and XPENDING keeps returning it. The plain fake
    returned an empty second page and hid a re-claim loop that a live proof
    against 6.0.14 exposed immediately."""

    def xpending_range(self, stream, group, min, max, count):
        self.xpending_calls += 1
        return self._pending          # always pending, exactly like the real thing


def test_a_claimed_entry_is_not_reclaimed_again_in_the_same_sweep():
    """REGRESSION. XCLAIM resets the idle timer but leaves the entry pending, so
    it re-qualifies immediately at a low idle threshold. Without a seen-set the
    sweep re-claims the same ids until it burns the scan limit — 10,000 iterations
    of real Redis calls per pass."""
    r = StickyFakeRedis([_p(b"1-0", 900_000)],
                        claim_result=[(b"1-0", {b"device_id": b"EJ0B8"})])
    out = _reclaim(r, "s", "g", "c", idle_ms=300_000)
    assert out == [(b"1-0", {b"device_id": b"EJ0B8"})]     # returned exactly ONCE
    assert r.claimed_ids == [b"1-0"]                       # claimed exactly ONCE
    assert r.xpending_calls <= 2                           # terminated promptly


def test_the_sweep_terminates_even_when_every_entry_stays_pending():
    r = StickyFakeRedis([_p(f"{i}-0".encode(), 900_000) for i in range(50)],
                        claim_result=[(f"{i}-0".encode(), {b"device_id": b"X"})
                                      for i in range(50)])
    out = _reclaim(r, "s", "g", "c", idle_ms=300_000)
    assert len(out) == 50 and len(set(i for i, _ in out)) == 50
    assert len(r.claimed_ids) == 50
