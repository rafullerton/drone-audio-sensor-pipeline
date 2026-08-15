"""Time pickers show a 24-hour clock, not AM/PM.

There is no HTML attribute for this — browsers choose 12h vs 24h from the
element's LANGUAGE. `en-GB` is a 24-hour locale, and since every one of these
fields is UTC it is apt as well as effective.

Pinned as a test because the fix is a single easily-dropped attribute that no
other code depends on, so nothing else would notice it going missing.
"""

from pathlib import Path

import pytest

TPL = Path(__file__).resolve().parents[1] / "src" / "admin" / "templates"
PAGES = ["magnetometer.html", "replay.html"]


@pytest.mark.parametrize("page", PAGES)
def test_every_datetime_input_declares_a_24_hour_locale(page):
    html = (TPL / page).read_text()
    total = html.count('type="datetime-local"')
    assert total, f"{page} should still have a datetime input"
    assert html.count('lang="en-GB" type="datetime-local"') == total, (
        f"{page}: every datetime-local needs the 24-hour locale, not just some")


def test_no_page_gains_an_unlocalised_datetime_input():
    """Catches a NEW picker added elsewhere without the locale."""
    missed = []
    for f in TPL.glob("*.html"):
        html = f.read_text()
        if html.count('type="datetime-local"') != html.count('lang="en-GB" type="datetime-local"'):
            missed.append(f.name)
    assert not missed, f"datetime inputs without a 24-hour locale: {missed}"
