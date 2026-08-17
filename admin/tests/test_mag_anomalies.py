"""Stored magnetometer anomaly events (Cosmos `mag_anomalies`).

Ingest owns the store; this covers the read path and — more importantly — the
things that must survive into the UI, because getting them wrong turns an
honest measurement into a false claim:

  * the azimuth is MAGNETIC (no declination model here)
  * a dipole gives an AXIS, so BOTH ends travel together and neither is "the"
    answer
  * `truncated` means the event may be half of a longer pass
  * quality is NOT yet validated (detector chat owns that from 2026-08-17)
"""

import pytest

from admin.repos.mag_anomalies import MAX_EVENTS, MagAnomalyRepo, _map


def _doc(**kw):
    d = {"id": "EJ0F3:1786973464209", "device_id": "EJ0F3", "monitor_id": "BENCH-022",
         "site_norm": "Jordan", "org": "Jackalope", "start_ms": 1786973464209,
         "duration_ms": 120, "peak_ut": 1.713, "azimuth_deg": 334.2,
         "azimuth_alt_deg": 154.2, "ambiguous": True, "north": "magnetic",
         "samples": 6, "truncated_start": False, "truncated_end": False,
         "threshold_ut": 1.5, "detector": "mag-residual-v1",
         "_rid": "x", "_etag": "y", "_ts": 1786973495}
    d.update(kw)
    return d


def test_the_mapping_keeps_both_ends_of_the_axis():
    """A dipole gives an axis. Dropping the alternate end would turn a coin flip
    into a stated direction."""
    m = _map(_doc())
    assert m["azimuth_deg"] == 334.2
    assert m["azimuth_alt_deg"] == 154.2
    assert m["ambiguous"] is True


def test_the_mapping_keeps_the_bearing_labelled_magnetic():
    assert _map(_doc())["north"] == "magnetic"


def test_ambiguity_is_read_from_the_doc_not_assumed():
    """Always true in the store today, but a future non-ambiguous detector must
    come through as itself rather than being forced back to an axis."""
    assert _map(_doc(ambiguous=False))["ambiguous"] is False


def test_a_doc_missing_the_flag_is_treated_as_ambiguous():
    d = _doc()
    del d["ambiguous"]
    assert _map(d)["ambiguous"] is True


@pytest.mark.parametrize("start,end", [(True, False), (False, True), (True, True)])
def test_touching_either_frame_boundary_marks_the_event_truncated(start, end):
    """Frames are contiguous, so a real pass CAN split into two events. Ingest
    flags rather than stitches (its replicas share no memory)."""
    m = _map(_doc(truncated_start=start, truncated_end=end))
    assert m["truncated"] is True


def test_an_untouched_event_is_not_marked_truncated():
    assert _map(_doc())["truncated"] is False


def test_system_fields_are_not_forwarded_to_the_page():
    m = _map(_doc())
    for junk in ("_rid", "_etag", "_ts", "_self", "_attachments"):
        assert junk not in m


def test_provenance_survives():
    """Which Gauger reported it, and which site/org it was stamped with."""
    m = _map(_doc())
    assert m["monitor_id"] == "BENCH-022"
    assert m["site"] == "Jordan" and m["org"] == "Jackalope"
    assert m["detector"] == "mag-residual-v1"


# --- the read ---------------------------------------------------------------

class _FakeContainer:
    def __init__(self, docs):
        self.docs, self.kwargs = docs, None

    def query_items(self, query=None, parameters=None, **kw):
        self.kwargs = {"query": query, "parameters": parameters, **kw}
        docs = self.docs

        class _It:
            def __aiter__(self):
                async def gen():
                    for d in docs:
                        yield d
                return gen()
        return _It()


def _repo(docs):
    r = MagAnomalyRepo.__new__(MagAnomalyRepo)
    r._container = _FakeContainer(docs)
    return r


def test_the_query_is_pinned_to_one_partition():
    """`/device_id` is the partition key — a cross-partition fan-out here would
    be a fleet scan per page load."""
    import asyncio
    r = _repo([_doc()])
    asyncio.run(r.events("EJ0F3", 0, 10**13))
    assert r._container.kwargs["partition_key"] == "EJ0F3"


def test_events_overlapping_the_window_are_selected_not_only_those_starting_in_it():
    """An event carries a duration; one that began just before the window is
    still visible in it."""
    import asyncio
    r = _repo([_doc()])
    asyncio.run(r.events("EJ0F3", 100, 200))
    q = r._container.kwargs["query"]
    assert "c.start_ms + c.duration_ms" in q and ">= @lo" in q


def test_an_unconfigured_repo_returns_nothing_rather_than_raising():
    """The panel goes quiet; the magnetometer page stays up."""
    import asyncio
    r = MagAnomalyRepo.__new__(MagAnomalyRepo)
    r._container = None
    assert asyncio.run(r.events("EJ0F3", 0, 1)) == []


def test_a_query_failure_is_swallowed():
    import asyncio

    class _Boom:
        def query_items(self, **kw):
            raise RuntimeError("cosmos is having a day")
    r = MagAnomalyRepo.__new__(MagAnomalyRepo)
    r._container = _Boom()
    assert asyncio.run(r.events("EJ0F3", 0, 1)) == []


def test_the_read_is_capped():
    import asyncio
    r = _repo([_doc(id=f"EJ0F3:{i}") for i in range(50)])
    assert len(asyncio.run(r.events("EJ0F3", 0, 10**13, limit=10))) == 10
    assert MAX_EVENTS <= 500


# --- what the page promises -------------------------------------------------

from pathlib import Path

TPL = Path(__file__).resolve().parents[1] / "src" / "admin" / "templates" / "magnetometer.html"
SRV = Path(__file__).resolve().parents[1] / "src" / "admin" / "server.py"


def test_the_page_offers_a_detection_chooser_and_a_time_chooser_and_both_collapse():
    html = TPL.read_text()
    assert 'id="mg-det"' in html, "detection selector"
    assert 'id="mg-cell-det"' in html and 'id="mg-cell-time"' in html
    assert html.count('class="mg-cell-h"') == 2, "one collapse control per cell"


def test_collapse_is_bound_by_delegation_before_anything_that_can_throw():
    """It was bound at the END of a ~560-line script, so any throw in between —
    the picker, a canvas, a fetch — left the headers inert. Delegation on the
    document, registered first, cannot be reached by that."""
    html = TPL.read_text()
    assert "closest('.mg-cell-h')" in html, "collapse should be delegated"
    body = html[html.index("<script>"):]
    bind = body.index("closest('.mg-cell-h')")
    for later in ("UTCPicker.attach", "loadDevices()", "getContext"):
        assert bind < body.index(later), f"collapse must bind before {later}"


def test_the_collapse_header_says_whether_it_is_open():
    html = TPL.read_text()
    assert "aria-expanded" in html


def test_choosing_a_detection_pads_the_window_by_thirty_seconds():
    html = TPL.read_text()
    assert "DET_PAD_MS = 30000" in html


def test_the_page_never_presents_these_as_confirmed():
    """Peaks sit just above threshold against a 1.2-1.4 uT quiescent max."""
    html = TPL.read_text()
    assert "UNVALIDATED" in html


def test_the_page_labels_the_axis_as_magnetic_and_shows_both_ends():
    html = TPL.read_text()
    assert "no declination applied" in html
    assert "azimuth_alt_deg" in html


def test_the_page_explains_that_no_events_can_mean_a_broken_sensor():
    """Ingest rejects railed/frozen/gapped frames BEFORE detection, so those
    sensors report zero events by construction — a fault, not a quiet site."""
    html = TPL.read_text()
    assert "not a quiet site" in html


def test_the_endpoint_states_the_caveats_it_cannot_enforce():
    src = SRV.read_text()
    assert '"validated": False' in src
    assert '"axis_not_direction": True' in src
