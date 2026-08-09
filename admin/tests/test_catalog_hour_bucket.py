"""Regression: the catalog's ``hour``/``hour_key`` stopped being a fixed-width
hour key when the OWA ring moved to 15-minute windows (2026-08-07 11:44Z).

    before  hour='2026/08/07/11'        hour_key='2026080711'      (10 chars)
    after   hour='2026/08/07/11-3000'   hour_key='2026080711-3000' (15 chars)

Consumers that slice/compare those as a plain hour bucket silently drop every
sub-hour window — which is what blanked the hourly coverage grid from the
cutover onward while older days still rendered. ``split_hour`` is the one place
that parsing happens; keep both shapes working.
"""

from admin.repos.catalog import split_hour


def test_legacy_hourly_window():
    assert split_hour("2026/07/17/08") == ("2026-07-17", 8)


def test_fifteen_minute_windows_bucket_to_their_hour():
    assert split_hour("2026/08/09/03-0000") == ("2026-08-09", 3)
    assert split_hour("2026/08/09/03-1500") == ("2026-08-09", 3)
    assert split_hour("2026/08/09/03-3000") == ("2026-08-09", 3)
    assert split_hour("2026/08/09/03-4500") == ("2026-08-09", 3)


def test_the_cutover_row_itself():
    assert split_hour("2026/08/07/11-3000") == ("2026-08-07", 11)


def test_midnight_and_last_hour_are_not_special():
    assert split_hour("2026/08/09/00-0000") == ("2026-08-09", 0)
    assert split_hour("2026/08/09/23-4500") == ("2026-08-09", 23)


def test_all_four_quarters_land_in_one_bucket():
    """The grid clamps an hour at 3600s, so the four quarter-hours of one hour
    must agree on their bucket or coverage lands in the wrong cell."""
    got = {split_hour(f"2026/08/08/14-{m:02d}00") for m in (0, 15, 30, 45)}
    assert got == {("2026-08-08", 14)}


def test_malformed_returns_none_rather_than_raising():
    for bad in ("", "garbage", "2026/08/09", "2026/08/09/xx", "2026/08/09/-1500",
                None):
        assert split_hour(bad) is None
