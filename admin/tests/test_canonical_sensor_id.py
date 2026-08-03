"""canonical_sensor_id collapses the three Shaw/ARGOS device-id aliases to one
canonical SH### so a physical sensor isn't split across identities."""
from admin.site import canonical_sensor_id as c


def test_three_shaw_aliases_collapse_to_one():
    assert c("ARGOS-SHAW-SH006") == c("ARGOS-SH006") == c("SH006") == "SH006"


def test_zero_padded_three_digits():
    assert c("SH000") == "SH000"
    assert c("ARGOS-SHAW-SH99") == "SH099"   # normalizes to 3-digit form
    assert c("SH050") == "SH050"


def test_non_shaw_pass_through_unchanged():
    for d in ("MV11A", "MESO-001", "PHONE-PATRICK-003", "DRONE-SENSOR-001", "GRANITE-003", "HNL01"):
        assert c(d) == d


def test_empty_and_none_safe():
    assert c("") == "" and c(None) == ""
