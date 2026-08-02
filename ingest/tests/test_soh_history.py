"""monitor_soh_docs attributes a co-located monitor's SoH to the sensor it watches
(e.g. a Gauger's health -> its paired gov station's soh_history). See soh_history."""
import json

from ingest.soh_history import monitor_soh_docs


def test_pairs_monitor_soh_onto_station():
    soh = {
        "GAUGER-1": json.dumps({"sohReportedAtMs": 1783000000000, "batteryPercent": 77,
                                "thermalState": "NOMINAL"}),
        "PHONE-9": json.dumps({"sohReportedAtMs": 1783000000001, "batteryPercent": 50}),
    }
    pairs = {"enrollA": json.dumps(
        {"gov_id": "MV38A", "gauger_id": "GAUGER-1", "method": "colocated"})}
    out = monitor_soh_docs(soh, pairs)
    assert len(out) == 1
    sensor_id, doc = out[0]
    assert sensor_id == "MV38A"                        # written under the STATION id
    assert doc["soh_source"] == "gauger" and doc["monitor_id"] == "GAUGER-1"
    assert doc["captured_ms"] == 1783000000000
    assert doc["batteryPercent"] == 77                 # monitor health carried verbatim


def test_skips_pairing_with_no_monitor_soh():
    pairs = {"e": json.dumps({"gov_id": "MV1", "gauger_id": "GONE"})}
    assert monitor_soh_docs({}, pairs) == []


def test_skips_incomplete_pairing():
    soh = {"GAUGER-1": json.dumps({"sohReportedAtMs": 1})}
    assert monitor_soh_docs(soh, {"e": json.dumps({"gov_id": "MV1"})}) == []   # no gauger_id


def test_accepts_dict_values_and_captured_ms_fallback():
    soh = {"G": {"captured_ms": 5, "batteryPercent": 1}}   # dict, no sohReportedAtMs
    pairs = {"e": {"gov_id": "S", "gauger_id": "G"}}
    out = monitor_soh_docs(soh, pairs)
    assert out and out[0][0] == "S" and out[0][1]["captured_ms"] == 5


def test_known_kit_fallback_when_no_colocation():
    # OCONUS bench monitor whose station can't auto-pair (0/0 GPS) — known-kit link.
    soh = {"BENCH-001": {"sohReportedAtMs": 9, "batteryPercent": 60}}
    out = monitor_soh_docs(soh, pairs={}, known_kit={"BENCH-001": "EE0CE"})
    assert out == [("EE0CE", {"sohReportedAtMs": 9, "batteryPercent": 60,
                              "captured_ms": 9, "soh_source": "gauger",
                              "monitor_id": "BENCH-001"})]


def test_colocation_wins_over_known_kit_for_same_station():
    soh = {"GAUGER-X": {"sohReportedAtMs": 1, "src": "coloc"},
           "BENCH-001": {"sohReportedAtMs": 2, "src": "kit"}}
    pairs = {"e": {"gov_id": "EE0CE", "gauger_id": "GAUGER-X"}}
    out = monitor_soh_docs(soh, pairs, known_kit={"BENCH-001": "EE0CE"})
    assert len(out) == 1 and out[0][0] == "EE0CE"
    assert out[0][1]["monitor_id"] == "GAUGER-X"   # auto co-location wins
