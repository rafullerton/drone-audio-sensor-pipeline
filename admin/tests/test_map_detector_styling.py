"""Phantom and Navi must not be the same red circle on the map.

A quad confirmation (Angels Envy -> Phantom, two independent modalities) and an
OWA direct publish (Navi, no validator stage at all) carry different evidentiary
weight. The map drew every detection in one colour, so that difference was
invisible exactly where an operator acts on it.

Keyed off the VALIDATOR, not the model: an OWA detection is
`validator=navi-direct` / `model_name=navi`, while a quad one is
`validator=Phantom` / `model_name=angels-envy` — keying off the model would label
the quad pipeline by its stage-1 gate rather than by what confirmed it.
"""

from pathlib import Path

import pytest

from admin.server import _detector_emblem, detection_family

TEMPLATE = (Path(__file__).resolve().parents[1]
            / "src" / "admin" / "templates" / "map.html")


@pytest.mark.parametrize("validator,model,family", [
    ("Phantom", "angels-envy", "phantom"),
    ("ganon-v6p", "angels-envy", "phantom"),      # historical docs
    ("ganon-v6p-cascade", "angels-envy", "phantom"),
    ("navi-direct", "navi", "navi"),
    ("Specter", "angels-envy", "specter"),
    ("Cask", "stillhouse-specter", "cask"),
    ("thrifty-direct", "thrifty", "other"),       # retired, still in 30d of records
])
def test_the_families_that_exist_in_the_data(validator, model, family):
    assert detection_family(validator, model) == family


def test_phantom_and_navi_are_different():
    assert detection_family("Phantom") != detection_family("navi-direct")


def test_the_model_is_only_a_fallback():
    """A quad detection's model is angels-envy; keying off it would mislabel the
    whole quad pipeline."""
    assert detection_family("Phantom", "angels-envy") == "phantom"
    assert detection_family("", "navi") == "navi", "model used only when no validator"
    assert detection_family(None, None) == "other"


def test_it_agrees_with_the_detections_table():
    """The map and the Detections emblem must never disagree about a row."""
    for v in ("Phantom", "ganon-v6p", "navi-direct"):
        emblem = _detector_emblem(v, None)
        assert emblem is not None
        assert emblem["title"].lower() == detection_family(v)


# --- the map actually draws it ------------------------------------------------

def test_rings_are_styled_per_detector():
    html = TEMPLATE.read_text()
    assert "DET_STYLE" in html and "detStyle(det.v)" in html
    for fam in ("phantom", "navi", "specter", "cask", "other"):
        assert fam + ":" in html, fam


def test_colour_is_not_the_only_signal():
    """Dash patterns vary too, so the distinction survives the satellite basemap
    and colour-blind readers."""
    html = TEMPLATE.read_text()
    assert "dashArray:st.dash" in html
    assert 'dash:"6 5"' in html and "dash:null" in html


def test_a_sensor_that_changes_detector_is_restyled():
    """Rings are keyed by device and reused; a site rerouted quad<->OWA would
    otherwise stay painted as whatever fired first."""
    html = TEMPLATE.read_text()
    assert "r.v !== det.v" in html and "r.marker.setStyle" in html


def test_the_legend_only_lists_what_was_seen():
    html = TEMPLATE.read_text()
    assert "noteDetector" in html and "legendSeen" in html
