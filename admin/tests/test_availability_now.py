"""The "now" layer of the coverage grid: an hour that has not happened yet is not
an outage, and how far behind live the archive is.

Two things used to read wrong on a live sensor. The current hour always rendered
as a fresh 75% gap (three quarter-hour slots that had not elapsed, tooltipped
`MISSING`), and `covered_pct` divided by whole calendar days — so at 01:00 UTC a
perfect sensor reported ~4% for "today". Both taught the operator to discount the
right-hand edge of the grid, which is exactly where a real stall shows up first.
"""

import asyncio
import datetime
import re
from pathlib import Path

import pytest

from admin.repos.catalog import CatalogRepo, _cell_tip, _dur

TEMPLATE = (Path(__file__).resolve().parents[1]
            / "src" / "admin" / "templates" / "availability.html")

UTC = datetime.timezone.utc


def _cell(windows):
    tiers = {}
    for w in windows:
        tiers[w["tier"]] = tiers.get(w["tier"], 0) + w["sec"]
    return {"sec": sum(w["sec"] for w in windows), "tiers": tiers, "windows": windows}


def _w(mm, tier="Hot", sec=900):
    return {"mm": mm, "sec": sec, "raw": sec, "tier": tier, "bytes": 1_000_000,
            "slot": 900, "span": sec - 5, "first": "", "last": ""}


# --- the hour in progress ----------------------------------------------------

def test_unelapsed_slots_are_not_missing():
    """22 minutes into the hour, only the :00 slot has closed. The :15 slot is
    still filling and :30/:45 have not started — calling any of them MISSING
    invents an outage every single hour."""
    tip = _cell_tip("2026-08-10", 7, _cell([_w(0)]), elapsed_min=22)
    assert "07:00–07:15  15m  Hot" in tip
    assert "07:15–07:30  not yet" in tip, "the slot is still open"
    assert "07:45–08:00  not yet" in tip
    assert "MISSING" not in tip


def test_the_hour_in_progress_is_counted_not_percentaged():
    """Any denominator for a partial hour is a guess about windows that have not
    closed yet, so the percentage drifts for entirely benign reasons. State the
    inventory instead."""
    tip = _cell_tip("2026-08-10", 7, _cell([_w(0)]), elapsed_min=22)
    assert "Coverage so far: 15m — hour in progress" in tip
    assert "Windows: 1 archived · 3 not yet" in tip
    assert "%" not in tip


def test_nothing_is_due_in_the_first_minutes_of_an_hour():
    tip = _cell_tip("2026-08-10", 7, _cell([]), elapsed_min=6)
    assert "Coverage so far: 0m — hour in progress" in tip
    assert "Windows: 0 archived · 4 not yet" in tip
    assert "MISSING" not in tip


def test_a_closed_slot_is_pending_through_the_flush_grace_then_missing():
    """The archiver flushes after the window closes, so a slot that shut 5
    minutes ago is not yet evidence of anything. One that shut 20 minutes ago
    is."""
    tip = _cell_tip("2026-08-10", 7, _cell([_w(0)]), elapsed_min=50)
    assert "07:15–07:30  MISSING" in tip, "closed at :30, grace expired by :45"
    assert "07:30–07:45  pending" in tip, "closed at :45, still inside the grace"
    assert "07:45–08:00  not yet" in tip, "still open"
    assert "Windows: 1 archived · 1 MISSING · 1 pending · 1 not yet" in tip


def test_the_hour_boundary_does_not_flip_a_fresh_slot_to_an_outage():
    """At 08:05 the 07:45–08:00 slot closed five minutes ago. Hour 07 is "past"
    but that slot is exactly as provisional as one in the hour now running —
    clamping elapsed time at 60 would report the freshest edge of the archive as
    MISSING once a minute past every hour."""
    tip = _cell_tip("2026-08-10", 7, _cell([_w(0), _w(15), _w(30)]), elapsed_min=65)
    assert "07:45–08:00  pending" in tip
    assert "MISSING" not in tip
    # ...and 40 minutes later the grace has run out.
    later = _cell_tip("2026-08-10", 7, _cell([_w(0), _w(15), _w(30)]), elapsed_min=105)
    assert "07:45–08:00  MISSING" in later


def test_past_hours_are_unchanged():
    tip = _cell_tip("2026-08-09", 3, _cell([_w(0), _w(30, "Cool")]))
    assert "Coverage: 30m of 60m (50%)" in tip
    assert "Windows present: 2 of 4" in tip and "due so far" not in tip
    assert "03:15–03:30  MISSING" in tip


# --- temperature -------------------------------------------------------------

def test_tooltip_names_the_temperature_and_flags_offline_archive():
    tip = _cell_tip("2026-06-01", 5, _cell([_w(0, "Archive"), _w(15, "Cold")]))
    assert "Temperature: Archive 15m · Cold 15m" in tip
    assert "needs rehydration" in tip, "Archive is offline — say so where it is seen"


def test_hot_hour_does_not_claim_rehydration():
    assert "rehydration" not in _cell_tip("2026-08-09", 1, _cell([_w(0)]))


# --- lag formatting ----------------------------------------------------------

@pytest.mark.parametrize("sec,want", [
    (0, "0s"), (45, "45s"), (60, "1m"), (1_380, "23m"),
    (3_600, "1h 00m"), (7_530, "2h 05m"), (86_400, "1d 0h"), (280_000, "3d 5h"),
])
def test_dur(sec, want):
    assert _dur(sec) == want


# --- hourly_coverage: span stops at now, and lag is measured against it -------

class _FakeContainer:
    """Stands in for the Cosmos container: `query_items` is an async iterable."""

    def __init__(self, docs):
        self._docs = docs

    def query_items(self, *, query, parameters=None, partition_key=None):
        async def gen():
            for d in self._docs:
                yield d
        return gen()


def _repo(docs):
    repo = CatalogRepo.__new__(CatalogRepo)
    repo._cfg = None
    repo._container = _FakeContainer(docs)
    return repo


def _doc(dt, *, mm=0, dur=900, tier="Hot"):
    """One 15-minute catalog row starting at `dt`."""
    start = int(dt.timestamp() * 1000)
    return {"hour": f"{dt:%Y/%m/%d/%H}-{mm:02d}00", "duration_s": dur, "tier": tier,
            "written_at_ms": start, "site": "Jordan", "size_bytes": 1_500_000,
            "first_captured_ms": start, "last_captured_ms": start + dur * 1000 - 5_000}


def _grid(docs, **kw):
    return asyncio.run(_repo(docs).hourly_coverage("DEV-1", **kw))


def test_span_stops_at_now_not_at_the_end_of_today():
    """A single day's grid, queried early in the UTC day, must not be divided by a
    full 24 h — that is the difference between "100% of what has happened" and a
    number that starts every day near 0% and climbs all day regardless of health.
    """
    now = datetime.datetime.now(UTC)
    if now.hour == 0 and now.minute < 20:
        pytest.skip("no elapsed time today yet to divide by")
    grid = _grid([], days=1)
    elapsed = now.hour * 3600 + now.minute * 60
    assert grid["span_sec"] <= elapsed + 120
    assert grid["span_sec"] < 86_400


def test_a_full_past_day_still_spans_24h():
    yesterday = (datetime.datetime.now(UTC) - datetime.timedelta(days=1)).date()
    grid = _grid([], days=1, end=yesterday.isoformat())
    assert 86_000 < grid["span_sec"] <= 86_400


def test_fresh_sensor_is_ok_and_a_stalled_one_is_bad():
    """Ages are pinned to `now` directly. Snapping the window to the top of its
    hour made this depend on the wall clock — at :50 the "fresh" doc landed 65
    min back and the test failed, which it duly did once it ran after lunch. And
    `days=2`, because `days=1` drops the 6 h-old doc for anyone running this
    within 6 h of UTC midnight."""
    now = datetime.datetime.now(UTC)
    # _doc stamps last_captured at start + 895 s, so start = now - 1495 s puts the
    # newest audio 10 min old: inside the 30 min a 15-min feed is allowed.
    grid = _grid([_doc(now - datetime.timedelta(seconds=1495))], days=2)
    assert grid["lag_state"] == "ok", "10 min behind is healthy for a 15-min window"
    assert 500 < grid["lag_sec"] < 700
    assert grid["window_min"] == 15
    assert grid["lag_ok_sec"] == 1800, "one 15m window + the 15m flush grace"

    stalled = _grid([_doc(now - datetime.timedelta(hours=6))], days=2)
    assert stalled["lag_state"] == "bad"
    assert stalled["lag_sec"] > 5 * 3600
    assert "h" in stalled["lag_text"]


def test_lag_is_suppressed_for_a_historical_range():
    """Ending the grid on an old date makes the lag a property of the query, not
    of the sensor — reporting "3 weeks behind" there would be a false alarm."""
    old = datetime.datetime.now(UTC) - datetime.timedelta(days=20)
    grid = _grid([_doc(old.replace(minute=0, second=0, microsecond=0))],
                 days=7, end=old.date().isoformat())
    assert grid["lag_state"] == "none"


def test_now_block_is_always_present_even_with_no_rows():
    grid = _grid([], days=7)
    now = datetime.datetime.now(UTC)
    assert grid["now_date"] == now.date().isoformat()
    assert grid["now_hour"] == now.hour
    assert 0 <= grid["now_pct"] <= 100
    assert grid["lag_state"] == "none", "no audio at all is not a lag reading"


# --- the grid has to actually draw it ----------------------------------------

def test_template_marks_now_and_future_cells():
    html = TEMPLATE.read_text()
    assert "td.now::after" in html, "the current hour needs a position-in-hour marker"
    assert "left:var(--now, 0%)" in html
    assert "--now:{{ grid.now_pct }}%" in html
    assert "td.future" in html and "repeating-linear-gradient" in html, (
        "hours that have not happened must not paint like missing audio")
    assert "grid.now_hour" in html and "grid.now_date" in html


def test_template_shows_how_far_behind_now_the_archive_is():
    html = TEMPLATE.read_text()
    assert "BEHIND NOW" in html and "grid.lag_text" in html
    assert "lag lag--{{ grid.lag_state }}" in html, "the readout must be colour-coded"
    assert ".lag--ok" in html and ".lag--warn" in html and ".lag--bad" in html, (
        "every state needs its own box — the stylesheet's bare `.ok` is a success "
        "banner while `.warn`/`.bad` are colour-only, so reusing the state word "
        "boxes the healthy case and leaves the unhealthy ones plain")
    assert "grid.lag_state != 'none'" in html, "hide it when it is not measurable"


def test_template_uses_a_hover_card_not_the_native_title():
    html = TEMPLATE.read_text()
    assert 'data-tip="{{ cell.tip }}"' in html
    assert 'title="{{ cell.tip }}"' not in html, (
        "the native title needs a ~1s dwell and lands wherever the OS likes — on a "
        "26px cell it is missed entirely")
    assert 'id="covtip"' in html
    assert re.search(r"data-date=\"\{\{ date \}\}\"", html), (
        "empty cells still need a tooltip, built client-side from date+hour")
