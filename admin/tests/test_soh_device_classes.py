"""The SOH page holds more than one kind of sensor, and the card was written
against exactly one of them.

PATRICK-023 is a Raspberry Pi audio kit, not an Android phone. It reported SoH
every ~13 s and delivered audio with a 1 s lag, and the page showed it DOWN — a
greyed, empty card — because the card greys on `d.bt == null` and a Pi has no
battery. Battery presence was standing in for "is this thing alive".

The fix has two halves, and both are load-bearing:

1. liveness comes from the two clocks that mean liveness (SoH age, audio
   delivery), never from whether a battery exists; and
2. the card keeps ONE layout, with each slot filled from whatever that device
   class actually measures — battery temp / CPU temp, battery % / core voltage,
   thermal headroom / throttle flags, screen / capture.

Gov ENSCO stations only ever worked because `gov_receiver` synthesizes
`batteryPercent`/`batteryTemperatureDeciC` for them; they must keep working
unchanged.
"""

import json
import re
from pathlib import Path

import pytest

from admin.server import _pi_stress, _rd_thermal_state, device_kind, soh_slots

TEMPLATE = (Path(__file__).resolve().parents[1]
            / "src" / "admin" / "templates" / "soh.html")

# Trimmed from the live PATRICK-023 heartbeat, 2026-08-11.
PI = {
    "appVersion": "pi-kit-1.1.0", "captureEnabled": True, "coreVoltageV": 1.35,
    "cpuTempC": 48.7, "deviceType": "Raspberry Pi 3 Model B Rev 1.2",
    "microphoneActive": True, "networkType": "wifi", "ntpSynchronized": True,
    "piModel": "Raspberry Pi 3 Model B Rev 1.2", "powerHealthy": True,
    "rootfsReadOnly": True, "softTempLimitEver": False, "softTempLimitNow": False,
    "spoolBacklogFiles": 0, "spoolDepth": 0, "spoolDropped": 0,
    "thermalState": "nominal", "throttledEver": True, "throttledNow": False,
    "underVoltageEver": True, "underVoltageNow": False, "uploadFailures": 0,
}
PHONE = {
    "appVersion": "Gen 3.50", "deviceType": "samsung SM-G950U1",
    "batteryTemperatureDeciC": 390, "batteryPercent": 73, "batteryHealth": 2,
    "screenOn": False, "thermalHeadroom": 0.42, "thermalState": "none",
}
STATION = {"deviceType": "ENSCO station", "batteryTemperatureDeciC": 305,
           "batteryPercent": 88}


# --- knowing which dialect a sensor speaks -----------------------------------

def test_kind_is_detected_from_what_the_device_reports():
    assert device_kind(PI) == "pi"
    assert device_kind(PHONE) == "phone"
    assert device_kind(STATION) == "station"


def test_a_pi_is_recognised_by_any_of_its_markers():
    """Detected from the heartbeat, not a registry, so a new kit shows up the
    moment it reports instead of when someone remembers to enrol it."""
    assert device_kind({"deviceType": "Raspberry Pi 4 Model B"}) == "pi"
    assert device_kind({"appVersion": "pi-kit-2.0.0"}) == "pi"
    assert device_kind({"piModel": "Raspberry Pi Zero 2 W"}) == "pi"


def test_an_unknown_device_falls_back_to_phone():
    """Phone is the majority and the richest layout — an unrecognised device
    renders as much as it can rather than showing nothing."""
    assert device_kind({}) == "phone"


# --- one layout, class-appropriate sources -----------------------------------

def test_the_big_temperature_is_cpu_on_a_pi_and_battery_on_a_phone():
    assert soh_slots(PI, "pi")["temp"] == 48.7
    assert soh_slots(PI, "pi")["temp_label"] == "CPU"
    assert soh_slots(PHONE, "phone")["temp"] == 39.0, "deci-C converted"
    assert soh_slots(PHONE, "phone")["temp_label"] == "BATT"


def test_the_power_slot_is_core_voltage_on_a_pi():
    s = soh_slots(PI, "pi")
    assert (s["pwr"], s["pwr_unit"], s["pwr_label"]) == (1.35, "V", "CORE")
    p = soh_slots(PHONE, "phone")
    assert (p["pwr"], p["pwr_unit"]) == (73, "%")


def test_capture_replaces_screen_on_a_pi():
    """A lit screen is a phone problem; capture running is the Pi equivalent of
    'doing its job' — and there ON is good, not bad."""
    assert soh_slots(PI, "pi")["cap_label"] == "CAPTURE"
    assert soh_slots(PI, "pi")["cap"] == 1
    assert soh_slots({**PI, "captureEnabled": False}, "pi")["cap"] == 0
    assert soh_slots({**PI, "microphoneActive": False}, "pi")["cap"] == 0
    assert soh_slots(PHONE, "phone")["cap_label"] == "SCREEN"


def test_station_and_phone_slots_are_unchanged():
    """ENSCO stations ride the phone layout via synthesized battery fields —
    this change must not disturb them."""
    s = soh_slots(STATION, "station")
    assert s["temp"] == 30.5 and s["pwr"] == 88 and s["temp_label"] == "BATT"


# --- throttling is the Pi's headroom -----------------------------------------

def test_actively_throttled_reads_like_a_phone_at_full_headroom():
    now = {**PI, "underVoltageNow": True}
    assert _pi_stress(now) == 1.0
    assert soh_slots(now, "pi")["stress"] == 1.0


def test_it_happened_once_is_a_warning_not_a_fault():
    """The live board reports throttledEver/underVoltageEver true with both
    'now' flags false — very common on a Pi, and it must not read as a fault."""
    assert _pi_stress(PI) == 0.75


def test_a_clean_board_reads_zero():
    clean = {**PI, "throttledEver": False, "underVoltageEver": False}
    assert _pi_stress(clean) == 0.0


def test_a_device_that_reports_no_flags_at_all_is_unknown_not_healthy():
    assert _pi_stress({}) is None


def test_an_actively_throttled_pi_does_not_render_as_nominal():
    """thermalState 'nominal' is the Pi's word for fine — but the device saying so
    must not outrank the firmware reporting a live throttle. The card floors
    severity on the active flags."""
    hot = soh_slots({**PI, "throttledNow": True}, "pi")
    assert hot["state_floor"] == 3
    assert max(_rd_thermal_state("nominal", hot["stress"], 48.7), hot["state_floor"]) >= 3

    quiet = soh_slots(PI, "pi")
    assert quiet["state_floor"] == 0, "ever-since-boot flags belong on the gauge"
    assert max(_rd_thermal_state("nominal", None, None), quiet["state_floor"]) == 0


# --- the spool is the Pi's early warning -------------------------------------

def test_upload_backlog_is_surfaced():
    s = soh_slots({**PI, "spoolBacklogFiles": 42, "spoolDropped": 7}, "pi")
    assert "spool 42" in s["extra"] and "drops 7" in s["extra"]


def test_a_past_brownout_is_stated_but_does_not_colour_the_gauge():
    """The live board has underVoltageEver/throttledEver set with nothing active.
    On a box whose job is continuous capture that is worth knowing — but it stays
    text, because a permanently amber gauge across a fleet is alarm fatigue."""
    s = soh_slots(PI, "pi")
    assert "brownout since boot" in s["extra"]
    assert s["stress"] == 0.75, "below the 0.85 amber threshold"


def test_a_genuinely_clean_pi_carries_no_text_at_all():
    clean = {**PI, "throttledEver": False, "underVoltageEver": False}
    assert soh_slots(clean, "pi")["extra"] == []


def test_power_fault_is_called_out():
    assert soh_slots({**PI, "powerHealthy": False}, "pi")["health_bad"] is True
    assert soh_slots(PI, "pi")["health_bad"] is False


# --- the bug that started this ------------------------------------------------

def test_card_does_not_grey_on_a_missing_battery():
    html = TEMPLATE.read_text()
    assert "d.bt==null || (d.age!=null && d.age>900)" not in html, (
        "greying on battery temperature marks every battery-less sensor as down")
    assert "sohDead && audDead" in html, (
        "liveness must come from the SoH heartbeat and audio delivery")


def test_card_reads_the_class_aware_slots():
    html = TEMPLATE.read_text()
    for token in ("d.temp", "d.temp_label", "d.stress", "d.cap_label", "d.kind==='pi'"):
        assert token in html, token
    assert "q('.btemp small')" in html, (
        ".btemp also holds the value span — setting its textContent wipes the reading")


@pytest.mark.parametrize("fixture,kind", [(PI, "pi"), (PHONE, "phone"), (STATION, "station")])
def test_every_class_fills_every_slot_key(fixture, kind):
    """The card reads a fixed set of keys; a class that omits one renders a stale
    value from whichever device was drawn before it."""
    s = soh_slots(fixture, kind)
    for k in ("temp", "temp_label", "pwr", "pwr_label", "pwr_unit", "stress",
              "stress_label", "cap", "cap_label", "health", "health_bad", "extra",
              "state_floor"):
        assert k in s, f"{kind} missing slot {k}"
