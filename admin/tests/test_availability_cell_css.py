"""The coverage grid's cell paint, and the tooltip inventory behind it.

History: the fill used to be class-based (`td.c1`..`td.c5`) and rendered BLANK,
because the base `table.cov td` rule is specificity (0,1,2) and a bare `td.cN` is
only (0,1,1). Counting `class="hit c5"` in rendered HTML passed the whole time —
the markup was never wrong. The fill is now an inline gradient, which outranks
every selector, and these tests assert the paint and the tooltip contents rather
than the markup.
"""

import re
from pathlib import Path

from admin.repos.catalog import TIER_COLOR, _cell_css, _cell_tip, split_window

TEMPLATE = (Path(__file__).resolve().parents[1]
            / "src" / "admin" / "templates" / "availability.html")


# --- the fill must stay inline, or the specificity trap can recur -------------

def test_cells_are_painted_inline_not_by_class():
    html = TEMPLATE.read_text()
    assert 'style="background:{{ cell.css }}"' in html, (
        "coverage cells must be painted with an inline style; a class-based fill "
        "is out-specified by `table.cov td` and renders blank")
    assert not re.search(r"td\.c[1-5]\b", html), "dead class-based fill rules remain"


# --- window bucketing across all three metadata generations ------------------

def test_split_window_handles_every_metadata_generation():
    assert split_window("2026/07/17/08") == ("2026-07-17", 8, 0)        # legacy hourly
    assert split_window("2026/08/09/03-0000") == ("2026-08-09", 3, 0)   # 15-min
    assert split_window("2026/08/09/03-1500") == ("2026-08-09", 3, 15)
    assert split_window("2026/08/09/03-3000") == ("2026-08-09", 3, 30)
    assert split_window("2026/08/09/03-4500") == ("2026-08-09", 3, 45)
    for bad in ("", "garbage", "2026/08/09/xx", "2026/08/09/03-xx00", None):
        assert split_window(bad) is None


# --- the fill encodes BOTH tier mix and share-of-hour ------------------------

def test_full_hour_single_tier_fills_the_cell():
    css = _cell_css({"Hot": 3600})
    assert TIER_COLOR["Hot"] in css and "0% 100%" in css
    assert "#161c23" not in css, "a full hour should leave no empty remainder"


def test_partial_hour_leaves_an_empty_remainder():
    css = _cell_css({"Hot": 900})           # 15 of 60 minutes
    assert "25%" in css and "#161c23 25% 100%" in css


def test_mixed_tiers_split_the_bar_proportionally():
    css = _cell_css({"Hot": 1800, "Cool": 900})   # 30m hot + 15m cool = 45m
    assert f"{TIER_COLOR['Hot']} 0% 50%" in css
    assert f"{TIER_COLOR['Cool']} 50% 75%" in css
    assert "#161c23 75% 100%" in css


def test_archive_is_a_distinct_colour_not_just_an_outline():
    assert TIER_COLOR["Archive"] in _cell_css({"Archive": 3600})
    assert len({*TIER_COLOR.values()}) == 4, "each tier needs its own hue"


def test_empty_hour_paints_as_empty():
    assert _cell_css({}) == "#161c23"


# --- the tooltip must say exactly what is present AND what is missing --------

def _cell(windows):
    tiers = {}
    for w in windows:
        tiers[w["tier"]] = tiers.get(w["tier"], 0) + w["sec"]
    return {"sec": sum(w["sec"] for w in windows), "tiers": tiers, "windows": windows}


def test_tooltip_lists_present_and_missing_quarter_hours():
    cell = _cell([{"mm": 0, "sec": 900, "raw": 900, "tier": "Hot", "bytes": 1_200_000},
                  {"mm": 30, "sec": 900, "raw": 900, "tier": "Cool", "bytes": 1_000_000}])
    tip = _cell_tip("2026-08-09", 3, cell)
    assert "2026-08-09 03:00–04:00 UTC" in tip
    assert "Coverage: 30m of 60m (50%)" in tip
    assert "Cool 15m" in tip and "Hot 15m" in tip
    assert "Windows present: 2 of 4" in tip
    assert "03:00–03:15  15m  Hot  1.2 MB" in tip
    assert "03:15–03:30  MISSING" in tip
    assert "03:45–04:00  MISSING" in tip


def test_tooltip_flags_a_blob_holding_more_than_its_slot():
    """duration_s legitimately exceeds the slot after a re-flush merge (2685s
    inside a 900s window was observed live). Coverage caps, the tooltip explains."""
    cell = _cell([{"mm": 45, "sec": 900, "raw": 2685, "tier": "Hot", "bytes": 3_000_000}])
    tip = _cell_tip("2026-08-07", 6, cell)
    assert "re-flush merged" in tip and "44m" in tip
    assert "Coverage: 15m of 60m" in tip, "the hour must not report >100%"
