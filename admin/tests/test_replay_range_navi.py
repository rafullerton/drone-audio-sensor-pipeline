"""Replay: arbitrary time ranges, and Navi as a callable backend.

The tab advertised a 0.25 h step but was hour-only in practice. `ganon_replay.py`
selects blobs with ``lo_h <= hour_key < hi_h`` where BOTH bounds are truncated to
``YYYYMMDDHH``, so any range inside one hour collapses to ``lo_h == hi_h`` and
matches nothing — a 02:23-02:47 run scanned zero blobs and reported no detections,
which is indistinguishable from "there was nothing there".

That filter lives in a vendored package, so the fix is in the admin layer: scan
whole hours, then trim the results back to what was actually asked for.

Navi is a separate matter — it is GANON's `local_white` ENGINE, not a config of
the v4 one (`ganon_v4_pkg` has no `ganon_cli_local_white.py`), so it needs its own
package root on PYTHONPATH and as cwd.
"""

from pathlib import Path

import pytest

from admin.replay import BACKENDS, ReplayRunner, _within, hour_span

TEMPLATE = (Path(__file__).resolve().parents[1]
            / "src" / "admin" / "templates" / "replay.html")


# --- the sub-hour case that used to scan nothing ------------------------------

def test_a_range_inside_one_hour_still_scans_that_hour():
    """The bug: floor(start) == floor(end) made the window filter empty."""
    scan_start, hours, lo, hi = hour_span("2026-08-12T02:23", "2026-08-12T02:47")
    assert scan_start == "2026-08-12T02:00:00Z"
    assert hours == 1.0, "must scan a whole hour, not 0.4"
    assert (lo, hi) == ("2026-08-12T02:23:00Z", "2026-08-12T02:47:00Z")


def test_a_range_spanning_hours_covers_every_partial_hour():
    scan_start, hours, _, _ = hour_span("2026-08-12T02:23", "2026-08-12T05:05")
    assert scan_start == "2026-08-12T02:00:00Z"
    assert hours == 4.0, "02, 03, 04 and the sliver of 05"


def test_an_exact_hour_is_not_padded():
    assert hour_span("2026-08-12T02:00", "2026-08-12T03:00")[1] == 1.0


def test_z_suffixed_and_naive_inputs_agree():
    """The picker yields naive local-looking text; the API may send Z."""
    assert hour_span("2026-08-12T02:23", "2026-08-12T02:47") == \
        hour_span("2026-08-12T02:23Z", "2026-08-12T02:47Z")


def test_end_before_start_is_rejected():
    for a, b in (("2026-08-12T05:00", "2026-08-12T02:00"),
                 ("2026-08-12T02:00", "2026-08-12T02:00")):
        with pytest.raises(ValueError):
            hour_span(a, b)


# --- trimming results back to the request -------------------------------------

def test_fires_outside_the_requested_range_are_dropped_and_counted():
    """Scanning 02:00-03:00 for a 02:23-02:47 request finds fires the operator did
    not ask about. Reporting them answers the wrong question; dropping them
    silently hides that the scan was wider."""
    ds = [{"detection_utc": "2026-08-12T02:05:00Z"},
          {"detection_utc": "2026-08-12T02:30:00Z"},
          {"detection_utc": "2026-08-12T02:59:00Z"}]
    kept, trimmed = _within(ds, "2026-08-12T02:23:00Z", "2026-08-12T02:47:00Z")
    assert [d["detection_utc"] for d in kept] == ["2026-08-12T02:30:00Z"]
    assert trimmed == 2


def test_a_fire_with_no_timestamp_is_kept():
    """Some FIRE lines carry only an offset. Losing a real detection to a
    formatting quirk is worse than showing one slightly outside the range."""
    kept, trimmed = _within([{"detection_utc": None, "start_s": 12.0}],
                            "2026-08-12T02:23:00Z", "2026-08-12T02:47:00Z")
    assert len(kept) == 1 and trimmed == 0


def test_boundaries_are_inclusive():
    ds = [{"detection_utc": "2026-08-12T02:23:00Z"},
          {"detection_utc": "2026-08-12T02:47:00Z"}]
    kept, trimmed = _within(ds, "2026-08-12T02:23:00Z", "2026-08-12T02:47:00Z")
    assert len(kept) == 2 and trimmed == 0


def test_a_duration_style_job_is_not_trimmed():
    """No end time means the caller used the old start+hours form; there is no
    range to trim against and everything scanned is wanted."""
    ds = [{"detection_utc": "2026-08-12T09:00:00Z"}]
    assert _within(ds, "2026-08-12T02:00:00Z", "") == (ds, 0)


# --- Navi is a different engine, not a different config -----------------------

def _runner(pkg="/pkg/ganon_v4", navi="/pkg/navi"):
    cfg = type("C", (), {"replay_enabled": True, "replay_pkg_root": pkg,
                         "replay_navi_pkg_root": navi, "replay_max_concurrent": 2})()
    return ReplayRunner(cfg)


def test_navi_runs_out_of_its_own_package_root():
    r = _runner()
    assert r.pkg_root("navi") == "/pkg/navi"
    assert r.pkg_root("randomforest") == "/pkg/ganon_v4"


def test_navi_uses_the_configs_the_live_detector_runs():
    """navi/src/navi/service.py defaults NAVI_CONFIG / NAVI_DETECTION_CONFIG /
    NAVI_TEMPLATE_BANK to exactly these, and detector-owa overrides none of them —
    so replaying Navi here reproduces production rather than an invented setup."""
    b = BACKENDS["navi"]
    assert b["main_config"] == "GE_init_local_white_config.json"
    assert b["detection_config"] == "SINGLE_STAT_local_white.json"
    assert b["template_bank"] == "template.npz"


def test_a_backend_whose_package_is_absent_is_not_offered(tmp_path):
    """A Navi option that 404s at run time is worse than no Navi option — the
    package is staged at image build, so an older image simply will not have it."""
    real = tmp_path / "ganon_v4"
    real.mkdir()
    r = _runner(pkg=str(real), navi=str(tmp_path / "missing"))
    assert "navi" not in r.available_backends()
    assert "randomforest" in r.available_backends()


def test_navi_falls_back_rather_than_silently_using_the_wrong_engine():
    """With no Navi root configured at all, pkg_root must NOT hand back the v4
    tree under the Navi label — that would run a different model than the name
    promises. It resolves to the v4 root, and `available_backends` is what keeps
    it off the menu (previous test)."""
    r = _runner(navi="")
    assert r.pkg_root("navi") == "/pkg/ganon_v4"


# --- the form ------------------------------------------------------------------

def test_the_form_takes_a_range_not_a_duration():
    html = TEMPLATE.read_text()
    assert 'name="start_utc"' in html and 'name="end_utc"' in html
    assert 'name="hours"' not in html, "the duration box is replaced by an end time"
    # Minute precision used to come from step="60" on a native picker. A native
    # picker shows AM/PM on a US browser, so the control is now the shared
    # 24-hour UTC picker writing into these hidden fields.
    assert "/static/utcpicker.js" in html, "should use the shared 24-hour picker"
    assert 'id="rp-start-pick"' in html and 'id="rp-end-pick"' in html


def test_the_form_states_that_whole_hours_are_scanned():
    html = TEMPLATE.read_text()
    assert "WHOLE-HOUR" in html
    assert "job.trimmed" in html and "job.scanned_hours" in html
