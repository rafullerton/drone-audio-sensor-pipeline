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


def test_the_choosers_collapse_WITHOUT_javascript():
    """Twice this shipped broken because collapse was scripted: a handler bound
    in JS is hostage to every line above it and to whatever the browser cached.
    <details> folds natively — no script, no binding, nothing to go stale."""
    html = TPL.read_text()
    assert 'id="mg-det"' in html, "detection selector"
    for cell in ("mg-cell-det", "mg-cell-time"):
        assert f'<details class="mg-cell mg-fold" id="{cell}" open>' in html, (
            f"{cell} must be <details>")
    assert html.count("<summary>") >= 2, "each cell needs its own summary"
    assert "mg-cell-h" not in html, "the scripted toggle should be gone"


def test_javascript_only_remembers_the_collapse_state():
    """If the remembering breaks, collapse still works."""
    html = TPL.read_text()
    assert "addEventListener('toggle'" in html, "state is saved on the native event"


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


# --- a Bench is a monitor, never a sensor ----------------------------------
# Mag was once filed under the reporting Bench, and an unpaired Bench still is
# (ingest's resolve_sensor falls back to the monitor id), so `mag/BENCH-*/`
# prefixes exist. The picker enumerates blob prefixes, which never forget: three
# stray frames at 12:13Z bought a permanent dropdown entry, and the list grew
# from 1 Bench to 19 in a single morning.

def test_frames_reads_a_mapped_bench_prefix_as_the_same_sensor():
    """A window spanning the re-filing cutover would otherwise show only its
    later half."""
    import asyncio

    from admin.repos.mag import MagRepo

    listed = []

    class _C:
        def list_blobs(self, name_starts_with=""):
            listed.append(name_starts_with)

            class _It:
                def __aiter__(self):
                    async def gen():
                        return
                        yield
                    return gen()
            return _It()

    r = MagRepo.__new__(MagRepo)
    r._container = _C()
    asyncio.run(r.frames("EJ0DE", 1_700_000_000_000, 1_700_000_060_000,
                         aliases=["BENCH-028"]))
    assert any("mag/EJ0DE/" in p for p in listed), "the sensor's own prefix"
    assert any("mag/BENCH-028/" in p for p in listed), "and its mapped Bench"


def test_frames_ignores_an_alias_that_repeats_the_device():
    import asyncio

    from admin.repos.mag import MagRepo

    listed = []

    class _C:
        def list_blobs(self, name_starts_with=""):
            listed.append(name_starts_with)

            class _It:
                def __aiter__(self):
                    async def gen():
                        return
                        yield
                    return gen()
            return _It()

    r = MagRepo.__new__(MagRepo)
    r._container = _C()
    asyncio.run(r.frames("EJ0DE", 1_700_000_000_000, 1_700_000_060_000,
                         aliases=["EJ0DE", None, ""]))
    assert len({p.split("/")[1] for p in listed}) == 1


def test_the_picker_never_offers_a_bench_to_anyone():
    """A monitor is not a place. Mapped Benches are read under their sensor;
    unmapped ones are not shown at all."""
    src = SRV.read_text()
    block = src[src.index('@app.get("/api/mag/devices"'):src.index('@app.get("/api/mag/anomalies"')]
    assert "if is_bench:\n                continue" in block
    assert "p.is_admin" not in block, "no admin exception any more"


def test_a_bench_event_is_relabelled_to_its_sensor_or_dropped():
    """The identity rule applies to the LIST too — never a phantom sensor."""
    src = SRV.read_text()
    block = src[src.index('@app.get("/api/mag/anomalies"'):src.index('@app.get("/api/mag/frames"')]
    assert 'r["device_id"] = gov' in block, "relabelled to the sensor it watches"
    assert "if not gov:" in block and "continue" in block, "unmapped Bench dropped"


def test_detections_can_be_browsed_across_every_sensor():
    """You cannot pick the right sensor until you know which one saw something."""
    src = SRV.read_text()
    block = src[src.index('@app.get("/api/mag/anomalies"'):src.index('@app.get("/api/mag/frames"')]
    assert "if device:" in block and "mag_anomalies.recent(" in block
    html = TPL.read_text()
    assert "'/api/mag/anomalies?limit=500&start_ms='" in html, (
        "the page browses without a device")


def test_the_detection_search_window_is_selectable():
    html = TPL.read_text()
    assert 'id="mg-det-window"' in html
    for secs in ("3600", "21600", "86400", "604800", "2592000"):
        assert f'value="{secs}"' in html, f"missing a {secs}s lookback"


def test_the_placeholder_never_says_none_while_there_are_detections():
    html = TPL.read_text()
    assert "— pick one of '+stored.length+' —" in html
    # No emitted option may read "— none"; the file may DISCUSS the word.
    assert "— none" not in html, "an option still renders as '— none'"


def test_stored_events_for_a_mapped_bench_are_read_under_the_sensor():
    """Read-side correction only — the rows stay exactly as written."""
    src = SRV.read_text()
    block = src[src.index('@app.get("/api/mag/anomalies"'):src.index('@app.get("/api/mag/frames"')]
    assert "b2s.items()" in block and "mag_anomalies.events(bench" in block


def test_the_bench_to_sensor_map_is_the_inverse_of_the_pairing():
    import asyncio
    import admin.server as S

    async def fake_pairing(_r):
        return {"EJ0DE": "BENCH-028", "EP0E6": "BENCH-009"}

    real, S._gov_bench_pairing = S._gov_bench_pairing, fake_pairing
    try:
        got = asyncio.run(S._bench_to_sensor(None))
    finally:
        S._gov_bench_pairing = real
    assert got == {"BENCH-028": "EJ0DE", "BENCH-009": "EP0E6"}


def test_the_same_instant_under_two_prefixes_is_read_once():
    """A re-filed frame can exist under both the sensor and its Bench. Two copies
    concatenated would double the samples and drag the time axis out."""
    import asyncio

    from admin.repos.mag import MagRepo

    class _C:
        def list_blobs(self, name_starts_with=""):
            dev = name_starts_with.split("/")[1]
            names = [f"mag/{dev}/2026/08/17/12-1200.json"]

            class _It:
                def __aiter__(self):
                    async def gen():
                        for n in names:
                            yield type("B", (), {"name": n})
                    return gen()
            return _It()

    r = MagRepo.__new__(MagRepo)
    r._container = _C()

    async def read_json(name):
        return {"captured_ms": 1786968720000, "duration_ms": 61639,
                "samples": 3083, "sample_rate": 50}
    r._read_json = read_json
    r._gather = MagRepo._gather.__get__(r, MagRepo)

    mans = asyncio.run(r.frames("EJ0DE", 1786968700000, 1786968800000,
                                aliases=["BENCH-028"]))
    assert len(mans) == 1, f"expected one frame per instant, got {len(mans)}"
    assert mans[0]["_stem"].startswith("mag/EJ0DE/"), "the sensor's own copy wins"


def test_a_capped_detection_list_says_so():
    """Silently cutting at the cap reads as 'that is all there was'."""
    src = SRV.read_text()
    block = src[src.index('@app.get("/api/mag/anomalies"'):src.index('@app.get("/api/mag/frames"')]
    assert '"truncated": len(rows) >= cap' in block
    assert "capped" in TPL.read_text()


def test_a_details_child_with_an_author_display_also_hides_when_closed():
    """<details> hides content via a UA rule, and an AUTHOR `display` beats a UA
    one regardless of specificity — so `.mg-cell-b{display:flex}` kept the body
    on screen while the element was closed. This shipped three times."""
    html = TPL.read_text()
    assert ".mg-cell-b{display:flex" in html, "the author display that causes it"
    assert ".mg-fold:not([open])>.mg-fold-b{display:none}" in html, (
        "an author display on a details child needs a closed-state rule too")


def test_the_whole_magnetometer_panel_folds_not_just_the_choosers():
    """The ask was the block titled MAGNETOMETER, not the selectors inside it."""
    html = TPL.read_text()
    assert '<details class="panel mg-fold" id="mg-panel" open>' in html
    assert "<summary><h2>Magnetometer</h2></summary>" in html, "the title is the handle"
    assert "<section class=\"panel\">\n  <h2>Magnetometer</h2>" not in html


def test_every_foldable_uses_the_same_mechanism():
    """One class pair, one closed-state rule — three copies is how the closed
    state gets forgotten on the next one added."""
    html = TPL.read_text()
    folds = html.count('mg-fold" id=') + html.count('mg-cell mg-fold" id=')
    assert folds >= 3, "panel + detection + time window"
    for cell in ("mg-panel", "mg-cell-det", "mg-cell-time"):
        assert f'id="{cell}" open>' in html, f"{cell} should start open"
    assert html.count(".mg-fold:not([open])>.mg-fold-b{display:none}") == 1


def test_the_panel_body_is_wrapped_so_it_can_be_hidden():
    """A <details> hides its non-summary children; the panel's content has to be
    in one wrapper carrying .mg-fold-b or the closed-state rule misses it."""
    html = TPL.read_text()
    i = html.index('id="mg-panel" open>')
    assert '<div class="mg-fold-b">' in html[i:i + 260], "body wrapper right after the summary"


def test_the_collapse_control_is_labelled_not_just_a_triangle():
    """Reported three times as "no collapse option" against a working toggle: a
    bare disclosure marker beside a label reads as decoration."""
    html = TPL.read_text()
    assert '.mg-fold>summary::after{content:"▾ hide"' in html, "an explicit hide chip"
    assert '.mg-fold:not([open])>summary::after{content:"▸ show"}' in html, (
        "and it must say 'show' when closed, so the state is legible")
    assert ".mg-fold>summary{list-style:none" in html, "no doubled-up native marker"


# --- hiding series on the trace --------------------------------------------

def test_every_drawn_series_has_a_toggle():
    """Anything on the trace can be switched off — on a shared autoscale one
    loud series flattens the rest."""
    html = TPL.read_text()
    for k in ("'x'", "'y'", "'z'", "'resid'", "'thr'", "'events'", "'stored'", "'bearing'"):
        assert f"{{k:{k}," in html, f"no toggle registered for {k}"
    assert 'id="mg-series"' in html, "the toggle row"


def test_each_drawn_series_is_guarded_by_its_toggle():
    html = TPL.read_text()
    for guard in ("if(!shown(p[0])) return;",          # x/y/z traces
                  "shown('resid')",                    # |residual|
                  "shown('thr')",                      # threshold line
                  "shown('events')?(data.events||[]):[]",
                  "shown('stored')?stored:[]",
                  "shown('bearing')?(data.bearings||[]):[]"):
        assert guard in html, f"draw path not guarded: {guard}"


def test_hiding_a_trace_rescales_the_axis():
    """Otherwise hiding the loud axis changes nothing you can see."""
    html = TPL.read_text()
    i = html.index("var n=data.n, all=[];")
    seg = html[i:i + 420]
    assert "if(shown('x')) all=all.concat(SX);" in seg
    assert "if(!all.length)" in seg, "with everything off the axis must still be sane"


def test_the_legend_cannot_name_a_hidden_series():
    html = TPL.read_text()
    i = html.index("var L=[], lx=padL+4;")
    seg = html[i:i + 500]
    for k in ("'x'", "'y'", "'z'", "'bearing'", "'resid'", "'stored'"):
        assert f"shown({k})" in seg, f"legend entry for {k} is not gated"


def test_the_stored_series_says_what_it_is():
    """It is ingest's committed events, not the page's own — the tooltip has to
    make that distinction because the two are drawn side by side."""
    html = TPL.read_text()
    i = html.index("{k:'stored'")
    tip = html[i:i + 260]
    assert "mag_anomalies" in tip and "INGEST" in tip
    j = html.index("{k:'events'")
    assert "THIS PAGE" in html[j:j + 200], "and 'events' must say it is recomputed here"


def test_toggle_state_survives_a_reload():
    html = TPL.read_text()
    assert "localStorage.setItem('mg.series.'" in html
    assert "localStorage.getItem('mg.series.'" in html
    assert "(v===null? true : v==='1')" in html, "unset means shown"
