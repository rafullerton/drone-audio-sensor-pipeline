"""The SOH card's IMU badge — grey / green / red.

Gauger GG 1.21 will start sending an `imu*` block. The three payloads below are
the ones supplied with the spec, verbatim: at rest, handled-right-now, and
knocked-then-quiet on hardware with no gyro and no significant-motion support.

⚠ NO GG 1.21 DEVICE EXISTS YET. These are the spec's own derived samples, not
captured off a handset, so nothing here has been checked against real hardware —
only against the contract as stated. First real heartbeat is the actual proof.

The judgement call worth pinning: "movement" is BOTH signals. `imuMoving` is the
one-shot sample's verdict at heartbeat time; `imuMotionEvents` is the hardware
latch counting bumps BETWEEN heartbeats the sample never saw. A unit knocked and
then left alone reports `imuMoving: false` with a non-zero latch, and calling
that "still" would hide exactly the event worth seeing.
"""

from pathlib import Path

from admin.server import imu_block

TEMPLATE = (Path(__file__).resolve().parents[1]
            / "src" / "admin" / "templates" / "soh.html")

# --- the three payloads from the spec, verbatim -------------------------------

AT_REST = {
    "imuSensors": "accel,gyro,mag,sigmotion", "imuMotionEvents": 0, "imuStatus": "ok",
    "imuAccelMagG": 1.0, "imuSamples": 5, "imuTiltDeg": 0.4, "imuOrientation": "face-up",
    "imuGyroMagDps": 0.2, "imuAccelWobbleG": 0.0, "imuMoving": False,
}
HANDLED = {
    "imuSensors": "accel,gyro,mag,sigmotion", "imuMotionEvents": 2,
    "imuLastMotionAgeS": 412, "imuStatus": "ok", "imuAccelMagG": 0.98, "imuSamples": 5,
    "imuTiltDeg": 42.3, "imuOrientation": "tilted", "imuGyroMagDps": 37.4,
    "imuAccelWobbleG": 0.02, "imuMoving": True,
}
NO_GYRO = {
    "imuSensors": "accel,mag", "imuMotionEvents": 0, "imuMotionWatch": "unsupported",
    "imuStatus": "ok", "imuAccelMagG": 1.0, "imuSamples": 5, "imuTiltDeg": 179.4,
    "imuOrientation": "face-down", "imuAccelWobbleG": 0.0, "imuMoving": False,
}


# --- the three colours --------------------------------------------------------

def test_a_device_reporting_no_imu_is_grey():
    """Every phone, Pi and gov station today — and Gauger before GG 1.21. Grey keeps
    an explicit "n/a": no-data vs normal is the one pair worth not leaving to colour
    alone, since both are otherwise silent."""
    b = imu_block({"batteryPercent": 73})
    assert b["state"] == "none" and b["label"] == "IMU n/a"
    assert imu_block(AT_REST)["label"] != b["label"]


def test_at_rest_is_green_and_says_only_IMU():
    """The block is marked IMU and the colour carries the state — only motion adds
    a word, so a healthy fleet is a row of quiet green badges."""
    b = imu_block(AT_REST)
    assert b["state"] == "still"
    assert b["label"] == "IMU"


def test_being_handled_is_red():
    b = imu_block(HANDLED)
    assert b["state"] == "moving"
    assert b["label"] == "⚠ IMU MOVING"


def test_knocked_then_quiet_is_green_again():
    """Payload 3: moved at some point, but nothing this interval. Both signals are
    per-interval, so the badge must recover rather than latch red forever."""
    b = imu_block(NO_GYRO)
    assert b["state"] == "still"


# --- the latch, which is the whole reason both signals count -------------------

def test_a_bump_between_heartbeats_reads_red_even_though_the_sample_was_still():
    """imuMoving False + a non-zero latch. Trusting only the one-shot sample would
    report this unit as undisturbed."""
    b = imu_block({**AT_REST, "imuMotionEvents": 2, "imuLastMotionAgeS": 412})
    assert b["state"] == "moving"
    assert b["label"] == "⚠ IMU MOVED ×2", "says it moved, not that it is moving"


def test_the_two_red_labels_are_distinguishable():
    assert imu_block(HANDLED)["label"] != \
        imu_block({**AT_REST, "imuMotionEvents": 1})["label"]


def test_gyro_only_movement_is_caught():
    """Per the spec: a smooth rotation barely perturbs gravity magnitude, so
    wobble alone would miss it — 37.4 °/s is the signal."""
    b = imu_block({**AT_REST, "imuMoving": True, "imuGyroMagDps": 37.4,
                   "imuAccelWobbleG": 0.0})
    assert b["state"] == "moving"


# --- degrading field-by-field --------------------------------------------------

def test_a_bad_status_is_grey_not_green():
    """A device that cannot read its IMU must not read as 'still' — that is the
    same colour as a healthy stationary unit."""
    b = imu_block({**AT_REST, "imuStatus": "error"})
    assert b["state"] == "none" and "error" in b["label"]
    assert "status: error" in b["tip"]


def test_a_bad_status_outranks_a_movement_flag():
    b = imu_block({**HANDLED, "imuStatus": "error"})
    assert b["state"] == "none", "an untrusted reading cannot assert movement either"


def test_missing_gyro_is_stated_not_blank():
    """Payload 3 has no gyro. 'no gyro' changes how much a stillness verdict is
    worth, so the tooltip says so rather than omitting the line."""
    assert "gyro: none" in imu_block(NO_GYRO)["tip"]
    assert "gyro 0.2 °/s" in imu_block(AT_REST)["tip"]


def test_missing_motion_hardware_is_called_out():
    """Without the latch, a quiet reading only means quiet at sample time."""
    tip = imu_block(NO_GYRO)["tip"]
    assert "no motion-detect hardware" in tip
    assert "no motion-detect hardware" not in imu_block(AT_REST)["tip"]


def test_a_partial_block_does_not_crash():
    """Every field is optional by design; the probe degrades field-by-field."""
    for partial in ({"imuMoving": False}, {"imuSensors": "accel"},
                    {"imuMotionEvents": 0}, {"imuStatus": "ok"}):
        b = imu_block(partial)
        assert b["state"] in ("still", "moving", "none")
        assert b["label"] and isinstance(b["tip"], str)


# --- tooltip contents ----------------------------------------------------------

def test_the_tooltip_carries_the_detail():
    tip = imu_block(HANDLED)["tip"]
    for frag in ("sensors: accel,gyro,mag,sigmotion", "tilted", "tilt 42.3°",
                 "accel 0.98 g", "wobble 0.02 g", "gyro 37.4 °/s", "samples: 5",
                 "2 motion events since last report"):
        assert frag in tip, frag


def test_last_motion_age_is_human_readable():
    assert "last 6m 52s ago" in imu_block(HANDLED)["tip"], "412 s"


def test_orientation_survives_without_tilt():
    assert "face-down" in imu_block(NO_GYRO)["tip"]


def test_singular_event_reads_correctly():
    assert "1 motion event since" in imu_block({**AT_REST, "imuMotionEvents": 1})["tip"]


# --- the card renders it -------------------------------------------------------

def test_the_card_has_an_imu_badge():
    html = TEMPLATE.read_text()
    assert 'class="badge imu"' in html
    assert "d.imu" in html and "imu.state==='moving'" in html
    assert "ib.title=imu.tip" in html, "tooltip must be wired"
