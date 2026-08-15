"""Time fields are a 24-hour picker, and that cannot be a native datetime input.

A browser renders `<input type="datetime-local">` in ITS OWN locale, so a US
machine shows AM/PM. No attribute overrides this — `lang="en-GB"` was shipped
once and does nothing in Chrome. Plain typed text fixes the clock but removes
the picker, which is worse for "show me around this time".

So the control is `static/utcpicker.js`: a native date input (a calendar has no
AM/PM to get wrong) plus explicit hour/minute selects. Every field is UTC.

Pinned because the instinct when touching these forms is to "improve" them back
into a native picker, which silently reintroduces AM/PM.
"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "src" / "admin"
TPL = ROOT / "templates"
PICKER = ROOT / "static" / "utcpicker.js"
PAGES = ["magnetometer.html", "replay.html"]


@pytest.mark.parametrize("page", PAGES)
def test_page_has_no_native_datetime_picker(page):
    html = (TPL / page).read_text()
    assert 'type="datetime-local"' not in html, (
        f"{page}: datetime-local renders AM/PM on a US browser")


def test_no_template_anywhere_uses_a_native_datetime_picker():
    bad = [f.name for f in TPL.glob("*.html")
           if 'type="datetime-local"' in f.read_text()]
    assert not bad, f"datetime-local (AM/PM on a US browser) in: {bad}"


@pytest.mark.parametrize("page", PAGES)
def test_page_loads_the_shared_utc_picker(page):
    html = (TPL / page).read_text()
    assert "/static/utcpicker.js" in html, f"{page} should use the shared picker"


def _code_only(js: str) -> str:
    """Strip comments — the file DISCUSSES AM/PM, it must not emit it."""
    import re
    js = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    return re.sub(r"^\s*//.*$", "", js, flags=re.M)


def test_the_picker_ships_a_full_24_hour_range():
    """00-23, not 1-12 with a meridiem."""
    js = _code_only(PICKER.read_text())
    assert "opts(24," in js, "hours must come from a 24-entry list"
    assert "AM" not in js and "PM" not in js, "no meridiem emitted by the picker"


def test_the_picker_reads_and_writes_utc_only():
    """A local-time getter here would silently shift every window."""
    js = _code_only(PICKER.read_text())
    for local in ("getHours(", "getMinutes(", "getDate(", "getFullYear("):
        assert local not in js, f"{local}) is local time — use the getUTC* form"
    assert "getUTCHours(" in js and "getUTCMinutes(" in js


def test_the_picker_accepts_both_separators():
    """The form ships "T"; a person types a space."""
    js = PICKER.read_text()
    assert "[ T]" in js, "setValue should accept 'YYYY-MM-DD HH:MM' or ...T..."


def test_replay_still_posts_the_fields_the_server_expects():
    """The picker is presentation — the wire contract must not move."""
    html = (TPL / "replay.html").read_text()
    assert 'name="start_utc"' in html and 'name="end_utc"' in html
    assert 'id="rp-start"' in html and 'id="rp-end"' in html


def test_replay_defaults_are_24h_and_space_separated():
    import re
    src = (ROOT / "server.py").read_text()
    assert 'strftime("%Y-%m-%d %H:%M")' in src, "replay start default should be 24h ISO"
    assert not re.search(r'strftime\("[^"]*%I', src), "no 12-hour (%I) time formatting"


def test_the_server_accepts_either_separator_from_the_form():
    """`_z` normalizes a typed space back to the ISO 'T' before parsing."""
    src = (ROOT / "server.py").read_text()
    assert '.replace(" ", "T")' in src
