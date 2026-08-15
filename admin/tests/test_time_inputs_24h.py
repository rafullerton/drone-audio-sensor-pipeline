"""Time fields are 24-hour, and that cannot be done with `datetime-local`.

A browser renders `<input type="datetime-local">` in ITS OWN locale, so a US
machine shows AM/PM. There is no attribute that overrides this — `lang="en-GB"`
was tried and does nothing in Chrome, which is why these fields are now plain
ISO text instead. Every one of them is UTC, where a 12-hour clock is a hazard.

Pinned because the natural instinct when touching these forms is to "improve"
them back into a native picker, which silently reintroduces AM/PM.
"""

from pathlib import Path

import pytest

TPL = Path(__file__).resolve().parents[1] / "src" / "admin" / "templates"
PAGES = ["magnetometer.html", "replay.html"]


@pytest.mark.parametrize("page", PAGES)
def test_page_has_no_native_datetime_picker(page):
    html = (TPL / page).read_text()
    assert 'type="datetime-local"' not in html, (
        f"{page}: datetime-local renders AM/PM on a US browser — use typed ISO text")


def test_no_template_anywhere_uses_a_native_datetime_picker():
    """Catches a NEW picker added on some other page."""
    bad = [f.name for f in TPL.glob("*.html")
           if 'type="datetime-local"' in f.read_text()]
    assert not bad, f"datetime-local (AM/PM on a US browser) in: {bad}"


@pytest.mark.parametrize("page", PAGES)
def test_typed_time_fields_accept_both_separators(page):
    """The pattern must allow the space a person types AND the "T" we ship."""
    html = (TPL / page).read_text()
    assert html.count(r"[ T]\d{2}:\d{2}") >= 1, (
        f"{page}: typed time field should accept 'YYYY-MM-DD HH:MM' or ...T...")


def test_replay_defaults_are_24h_and_space_separated():
    """A default of '2026-08-14 20:00' is unambiguous; '8:00 PM' is not."""
    import re
    src = (Path(__file__).resolve().parents[1] / "src" / "admin" / "server.py").read_text()
    assert 'strftime("%Y-%m-%d %H:%M")' in src, "replay start default should be 24h ISO"
    assert not re.search(r'strftime\("[^"]*%I', src), "no 12-hour (%I) time formatting"
