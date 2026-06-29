"""Unit tests for the device-registry doc builder (pure; no Cosmos needed)."""

from seed_device_registry import _roster_entries, build_registry_docs


def test_shape_and_first_wins_dedupe():
    entries = [
        # coord-bearing roster entry
        {"device_id": "ARGOS-SH003", "lat": 33.97, "lon": -80.44, "site": "Shaw",
         "origin": "argos", "device_type": "bridge", "source": "shaw_roster"},
        # gap-fill (site/origin only) for the SAME device — must not override coords
        {"device_id": "ARGOS-SH003", "site": "other", "origin": "x",
         "source": "ingest_device_map"},
        {"device_id": "WEBCAM-PANAMA", "lat": 8.6, "lon": -80.1, "site": "Panama",
         "origin": "webcam", "device_type": "webcam", "source": "webcam_roster"},
        {"device_id": "", "site": "skip"},  # blank skipped
        {"device_id": None},  # None skipped
    ]
    by_id = {d["device_id"]: d for d in build_registry_docs(entries, now_ms=123)}

    assert set(by_id) == {"ARGOS-SH003", "WEBCAM-PANAMA"}
    a = by_id["ARGOS-SH003"]
    assert a["id"] == "ARGOS-SH003"  # id == device_id (Cosmos doc id)
    assert (a["lat"], a["lon"]) == (33.97, -80.44)
    assert a["site"] == "Shaw" and a["origin"] == "argos"  # first wins, not gap-fill
    assert a["device_type"] == "bridge" and a["source"] == "shaw_roster"
    assert a["status"] == "active" and a["registered_at"] == 123
    assert by_id["WEBCAM-PANAMA"]["origin"] == "webcam"


def test_device_map_gap_fill_has_no_coords():
    docs = build_registry_docs(
        [{"device_id": "PHONE-X", "site": "S", "origin": "device",
          "source": "ingest_device_map"}],
        now_ms=1,
    )
    assert len(docs) == 1
    d = docs[0]
    assert d["device_id"] == "PHONE-X"
    assert d["lat"] is None and d["lon"] is None
    assert d["origin"] == "device" and d["status"] == "active"


def test_roster_seeds_legacy_argos_shaw_alias():
    """Every current ARGOS-SH### roster sensor also seeds a legacy
    ARGOS-SHAW-SH### alias (same site/coords, retired) so pre-rename archive
    data still resolves a site."""
    by_id = {e["device_id"]: e for e in _roster_entries()}
    current = [d for d in by_id if d.startswith("ARGOS-SH") and not d.startswith("ARGOS-SHAW")]
    assert current, "expected ARGOS-SH### roster entries"
    for cur in current:
        legacy = cur.replace("ARGOS-", "ARGOS-SHAW-", 1)
        assert legacy in by_id, f"missing legacy alias {legacy}"
        assert by_id[legacy]["site"] == by_id[cur]["site"]
        assert (by_id[legacy]["lat"], by_id[legacy]["lon"]) == (by_id[cur]["lat"], by_id[cur]["lon"])
        assert by_id[legacy]["source"] == "shaw_roster_legacy"
        assert by_id[legacy]["status"] == "retired"
