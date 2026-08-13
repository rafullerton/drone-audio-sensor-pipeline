"""Which app is enrolling, on the Pending Phones page.

There is no software-name field to read. An enrollment stores only kid / site /
attestation_level / reason / public_key_jwk / model / app_version / first_seen,
and none of the apps send a package or app name. `monitorType` IS a real field —
Gauger reports it — but only in SoH, which arrives *after* approval, so it cannot
help on the screen where the admit decision is made.

That leaves the version-string prefix, which is a convention rather than a
contract. Two device families share hardware (a Gauger and a Bonded phone are both
SM-G766U1), so the Device column cannot disambiguate them either — the version
prefix is genuinely the only signal available at this point.
"""

from pathlib import Path

import pytest

from admin.server import monitor_kind

TEMPLATE = (Path(__file__).resolve().parents[1]
            / "src" / "admin" / "templates" / "pending.html")


@pytest.mark.parametrize("version,family", [
    ("GG 1.20", "Gauger"),
    ("GG 1.17", "Gauger"),
    ("SH 1.12", "Stillhouse"),
    ("SH 1.6", "Stillhouse"),
    ("Bonded 4.2", "Bonded"),
    ("Gen 3.50", "Bonded"),          # same app, pre-4.x naming
    ("Gen 3.29", "Bonded"),
    ("pi-kit-1.1.0", "Pi kit"),
])
def test_every_live_version_string_maps(version, family):
    """These are the exact appVersion values in the fleet on 2026-08-13."""
    assert monitor_kind(version) == family


def test_case_and_padding_do_not_matter():
    assert monitor_kind("  gg 1.20 ") == "Gauger"
    assert monitor_kind("BONDED 4.2") == "Bonded"


def test_an_unrecognised_version_is_not_guessed():
    """On a screen whose job is deciding what to admit, a confident wrong label is
    worse than an honest blank."""
    for v in ("Foo 9.9", "1.2.3", "agent-2.0"):
        assert monitor_kind(v) == "unknown", v


def test_a_missing_version_is_blank_not_unknown():
    """No version reported at all is a different fact from a version we cannot
    place — the column shows an em dash, not 'unknown'."""
    for v in ("", None, "   "):
        assert monitor_kind(v) == ""


def test_gen_prefix_does_not_swallow_unrelated_strings():
    """`Gen ` needs its trailing space — 'Generic 1.0' is not a Bonded phone."""
    assert monitor_kind("Generic 1.0") == "unknown"


def test_sh_prefix_does_not_swallow_unrelated_strings():
    assert monitor_kind("SHIELD 2.0") == "unknown"


# --- the column is actually rendered ------------------------------------------

def test_the_table_has_a_monitor_column():
    html = TEMPLATE.read_text()
    assert "<th>App ver</th><th" in html and ">Monitor</th>" in html
    assert "r.monitor" in html


def test_unknown_renders_distinctly_from_a_real_family():
    html = TEMPLATE.read_text()
    assert "r.monitor == 'unknown'" in html, (
        "an unplaceable version must read as 'unknown', not as a family name")
