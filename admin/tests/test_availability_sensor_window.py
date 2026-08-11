"""Availability's sensor picker lists only sensors with audio in the window.

The picker was populated from a `SELECT DISTINCT device_id` over the whole
catalog, so it offered every station that ever recorded — regardless of the
selected range. Picking one that had nothing in the window rendered an empty
grid, and the only way to find out was to try each in turn.

The risk in narrowing it is the authorization check: the route used the same
list to decide whether a sensor was viewable, so filtering it by window would
404 a sensor the user may legitimately see the moment they moved the window off
its data. Display and permission are now different sets.
"""

import asyncio
import datetime

from admin.repos.catalog import CatalogRepo, window_bounds
from admin.server import narrow_to_window

UTC = datetime.timezone.utc


# --- one definition of "the window" ------------------------------------------

def test_window_bounds_covers_the_whole_end_day():
    start_d, end_d, lo, hi = window_bounds(7, "2026-08-10")
    assert start_d.isoformat() == "2026-08-04" and end_d.isoformat() == "2026-08-10"
    assert datetime.datetime.fromtimestamp(lo / 1000, UTC).strftime("%H:%M") == "00:00"
    assert datetime.datetime.fromtimestamp(hi / 1000, UTC).strftime("%H:%M") == "23:59"


def test_window_bounds_is_inclusive_of_both_end_days():
    _, _, lo, hi = window_bounds(1, "2026-08-10")
    assert (hi - lo) > 86_399_000, "a 1-day window is that whole day"


def test_window_bounds_survives_a_hand_edited_url():
    today = datetime.date(2026, 8, 10)
    for bad in ("", "garbage", "2026-13-99"):
        _, end_d, _, _ = window_bounds(30, bad, today=today)
        assert end_d == today, bad


def test_window_bounds_clamps_days():
    """A falsy `days` means "unset" and takes the 30-day default (the shape the
    query string arrives in); anything past a year is clamped to 365."""
    start_d, end_d, _, _ = window_bounds(0, "2026-08-10")
    assert (end_d - start_d).days == 29
    start_d, end_d, _, _ = window_bounds(9999, "2026-08-10")
    assert (end_d - start_d).days == 364


# --- the query actually filters ----------------------------------------------

class _FakeContainer:
    def __init__(self, docs):
        self.docs, self.query, self.params = docs, None, None

    def query_items(self, *, query, parameters=None, partition_key=None):
        self.query, self.params = query, parameters

        async def gen():
            for d in self.docs:
                yield d
        return gen()


def _repo(docs):
    repo = CatalogRepo.__new__(CatalogRepo)
    repo._cfg, repo._container = None, _FakeContainer(docs)
    return repo


def test_unbounded_call_is_unchanged():
    repo = _repo([{"device_id": "A", "site": "Shaw"}])
    asyncio.run(repo.sensors())
    assert "WHERE" not in repo._container.query
    assert not repo._container.params


def test_windowed_call_bounds_on_the_same_field_the_grid_uses():
    repo = _repo([{"device_id": "A", "site": "Shaw"}])
    asyncio.run(repo.sensors(lo_ms=1000, hi_ms=2000))
    q = repo._container.query
    assert "c.last_captured_ms >= @lo" in q and "c.last_captured_ms <= @hi" in q, (
        "must bound the same field hourly_coverage queries, or the picker and "
        "the grid will disagree about what the window contains")
    assert {p["name"]: p["value"] for p in repo._container.params} == {
        "@lo": 1000, "@hi": 2000}


def test_a_partial_window_is_not_treated_as_bounded():
    """Half a range would silently query an open-ended window."""
    repo = _repo([])
    asyncio.run(repo.sensors(lo_ms=1000, hi_ms=0))
    assert "WHERE" not in repo._container.query


# --- narrowing the picker ----------------------------------------------------

ALLOWED = [{"device_id": "A", "site": "Shaw"},
           {"device_id": "B", "site": "Shaw"},
           {"device_id": "C", "site": "Jordan"}]


def test_sensors_without_audio_in_the_window_are_dropped():
    assert [o["device_id"] for o in narrow_to_window(ALLOWED, {"A", "C"})] == ["A", "C"]


def test_an_empty_window_offers_nothing():
    assert narrow_to_window(ALLOWED, set()) == []


def test_the_current_selection_survives_a_window_with_no_data():
    """Moving the window off the selected sensor's data must not blank the
    control — that reads as a lost selection, not as an answer."""
    out = narrow_to_window(ALLOWED, {"A"}, sel="C")
    assert [o["device_id"] for o in out] == ["A", "C"]
    assert next(o for o in out if o["device_id"] == "C")["empty"] is True
    assert "empty" not in next(o for o in out if o["device_id"] == "A")


def test_a_selection_that_does_have_data_is_not_flagged_empty():
    out = narrow_to_window(ALLOWED, {"A", "C"}, sel="C")
    assert all("empty" not in o for o in out)


def test_narrowing_never_invents_a_sensor_outside_the_allowed_set():
    """The RBAC boundary: a windowed id the principal cannot see, or a selection
    they are not entitled to, must not appear."""
    assert narrow_to_window(ALLOWED, {"A", "ZZZ"}) == [{"device_id": "A", "site": "Shaw"}]
    assert narrow_to_window(ALLOWED, {"A"}, sel="ZZZ") == [
        {"device_id": "A", "site": "Shaw"}]


def test_narrowing_does_not_mutate_the_allowed_set():
    """`allowed` is what authorization is checked against — stamping `empty`
    onto it would leak a display flag into the permission set."""
    before = [dict(o) for o in ALLOWED]
    narrow_to_window(ALLOWED, {"A"}, sel="C")
    assert ALLOWED == before


# --- one option per sensor ----------------------------------------------------
# `SELECT DISTINCT c.device_id, c.site` is distinct on the PAIR, so a sensor whose
# site label changed over its life came back once per label and was listed that
# many times. Live catalog: 253 rows for 190 sensors, 57 repeated.

from admin.server import _one_row_per_sensor  # noqa: E402


def test_a_sensor_with_several_site_labels_is_listed_once():
    rows = [{"device_id": "MV6A", "site": "Maryland"},
            {"device_id": "MV6A", "site": "Null Island"},
            {"device_id": "MV6A", "site": "Florida"},
            {"device_id": "MV6A", "site": "New York"}]
    assert [o["device_id"] for o in _one_row_per_sensor(rows)] == ["MV6A"]


def test_a_real_site_beats_a_placeholder():
    for placeholder in ("Null Island", "", "North Atlantic", "Unknown"):
        out = _one_row_per_sensor([{"device_id": "MV13A", "site": placeholder},
                                   {"device_id": "MV13A", "site": "Israel"}])
        assert out[0]["site"] == "Israel", placeholder


def test_the_label_does_not_flip_with_result_order():
    """Two real labels (MV12A is stamped both Kuwait and Iraq). Either is
    defensible, but the picker must not change between refreshes."""
    a = _one_row_per_sensor([{"device_id": "MV12A", "site": "Kuwait"},
                             {"device_id": "MV12A", "site": "Iraq"}])
    b = _one_row_per_sensor([{"device_id": "MV12A", "site": "Iraq"},
                             {"device_id": "MV12A", "site": "Kuwait"}])
    assert a == b == [{"device_id": "MV12A", "site": "Iraq"}]


def test_all_placeholders_still_yields_a_row():
    out = _one_row_per_sensor([{"device_id": "X", "site": "Null Island"},
                               {"device_id": "X", "site": ""}])
    assert len(out) == 1, "a sensor we cannot place is still a sensor"


def test_narrowing_lists_each_windowed_sensor_once():
    allowed = [{"device_id": "A", "site": "Shaw"}, {"device_id": "A", "site": "Null Island"},
               {"device_id": "B", "site": "Jordan"}]
    out = narrow_to_window(allowed, {"A", "B"})
    assert out == [{"device_id": "A", "site": "Shaw"}, {"device_id": "B", "site": "Jordan"}]
