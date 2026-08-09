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

def _w(mm, sec, tier="Hot", raw=None):
    return {"mm": mm, "sec": sec, "tier": tier, "raw": raw if raw is not None else sec,
            "bytes": 1_000_000, "first": "", "last": ""}


def test_full_hour_single_tier_fills_the_cell():
    css = _cell_css([_w(0, 900), _w(15, 900), _w(30, 900), _w(45, 900)])
    assert TIER_COLOR["Hot"] in css and "#161c23" not in css


def test_blocks_are_positioned_in_TIME_not_packed_left():
    """3-4 blocks per hour: a window at :45 must start 75% across. Packing left
    would render ':00 + :45 present' identically to ':00 + :15' — a different
    outage."""
    css = _cell_css([_w(0, 900), _w(45, 900)])
    assert f"{TIER_COLOR['Hot']} 0% 25%" in css
    assert "#161c23 25% 75%" in css, "the :15-:45 gap must render in place"
    assert f"{TIER_COLOR['Hot']} 75% 100%" in css


def test_two_different_gap_shapes_do_not_look_identical():
    early = _cell_css([_w(0, 900), _w(15, 900)])
    split = _cell_css([_w(0, 900), _w(45, 900)])
    assert early != split, "same total coverage, different hours — must differ"


def test_mixed_tiers_keep_their_time_slots():
    css = _cell_css([_w(0, 900, "Hot"), _w(30, 900, "Cool")])
    assert f"{TIER_COLOR['Hot']} 0% 25%" in css
    assert f"{TIER_COLOR['Cool']} 50% 75%" in css
    assert "#161c23 25% 50%" in css and "#161c23 75% 100%" in css


def test_legacy_hourly_window_fills_the_whole_cell():
    css = _cell_css([_w(0, 3600)])
    assert f"{TIER_COLOR['Hot']} 0% 100%" in css and "#161c23" not in css


def test_archive_is_a_distinct_colour_not_just_an_outline():
    assert TIER_COLOR["Archive"] in _cell_css([_w(0, 3600, "Archive")])
    assert len({*TIER_COLOR.values()}) == 4, "each tier needs its own hue"


def test_empty_hour_paints_as_empty():
    assert _cell_css([]) == "#161c23"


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


def test_tooltip_distinguishes_repeated_content_from_out_of_slot_bursts():
    """duration_s can exceed its slot two different ways, and the wall span tells
    them apart. Both were observed live on MV12A 2026-08-07."""
    # 45m of content inside a 15m wall span -> the minutes repeat (~3x)
    repeated = _cell([{"mm": 0, "sec": 900, "raw": 2700, "tier": "Hot",
                       "bytes": 3_000_000, "slot": 900, "span": 897,
                       "first": "07:00:01", "last": "07:14:58"}])
    tip = _cell_tip("2026-08-07", 7, repeated)
    assert "content repeats" in tip and "45m of audio in a 15m slot" in tip
    assert "3.0x" in tip
    assert "Coverage: 15m of 60m" in tip, "the hour must not report >100%"

    # content fits the elapsed time, but that time runs past the slot
    outside = _cell([{"mm": 0, "sec": 900, "raw": 1800, "tier": "Hot",
                      "bytes": 3_000_000, "slot": 900, "span": 1907,
                      "first": "00:05:50", "last": "00:37:37"}])
    tip2 = _cell_tip("2026-08-07", 0, outside)
    assert "outside this slot" in tip2 and "content repeats" not in tip2
