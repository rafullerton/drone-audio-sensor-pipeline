"""The SOH page's AUDIO badge, and why it is judged on delivery time.

`sensors:audio` carries two clocks. `recv_ms` is when a burst reached us;
`last_ms` is when the audio was captured. The Sensors page has always used
`recv_ms` — the voice-filter that writes the hash says so outright: *"the
DELIVERY-liveness signal the admin Sensors page uses — distinct from last_ms
(capture time) so a batch/pull feed whose captured_ms lags hours (gov blob, Shaw
pull) still reads online when actively sending."*

`/api/soh/status` never adopted it and judged the badge on `last_ms` against a
hardcoded 900 s. So a gov station shipping ENSCO batches hours behind capture
read `online` on Sensors and `○ NO AUDIO` on SOH at the same moment — a false
alarm on the page an operator checks first. Both pages now share one rule.
"""

import json
import re
import time
from pathlib import Path

from admin.repos.sensors import audio_ages

TEMPLATE = (Path(__file__).resolve().parents[1]
            / "src" / "admin" / "templates" / "soh.html")
SERVER = (Path(__file__).resolve().parents[1] / "src" / "admin" / "server.py")


def _hb(*, recv_age_s=None, cap_age_s=None):
    now_ms = time.time() * 1000
    m = {}
    if cap_age_s is not None:
        m["last_ms"] = int(now_ms - cap_age_s * 1000)
    if recv_age_s is not None:
        m["recv_ms"] = int(now_ms - recv_age_s * 1000)
    return json.dumps(m)


# --- the bug ------------------------------------------------------------------

def test_a_feed_delivering_now_but_hours_behind_capture_is_live():
    """The EJ0B8 profile: bursts arriving every few seconds, carrying audio
    captured 4 h ago. Delivery is healthy; only the capture lag is notable."""
    deliv, cap = audio_ages(_hb(recv_age_s=12, cap_age_s=4 * 3600), time.time())
    assert deliv is not None and deliv < 60, "delivering right now"
    assert cap is not None and cap > 3 * 3600, "capture lag still visible"


def test_capture_lag_is_reported_separately_not_folded_into_the_verdict():
    """Fixing the false alarm must not hide the lag — it is a real condition,
    just a different one from 'this sensor stopped sending'."""
    deliv, cap = audio_ages(_hb(recv_age_s=5, cap_age_s=7200), time.time())
    assert cap - deliv > 7000


def test_a_genuinely_dark_sensor_is_still_dark():
    """The fix must not make everything look alive: no delivery for hours is an
    outage no matter how fresh the capture stamp claims to be."""
    deliv, _ = audio_ages(_hb(recv_age_s=6 * 3600, cap_age_s=6 * 3600), time.time())
    assert deliv > 5 * 3600


# --- compatibility with heartbeats written before recv_ms existed -------------

def test_last_ms_is_the_delivery_fallback_when_recv_ms_is_absent():
    deliv, cap = audio_ages(_hb(cap_age_s=30), time.time())
    assert deliv is not None and deliv < 90
    assert cap == deliv, "one clock is all we have; it has to serve for both"


def test_unknown_is_not_dark():
    """A missing or corrupt heartbeat means we do not know — the badge shows
    'n/a'. Reporting it as an outage would invent one."""
    for raw in (None, "", "not json", "{}", '{"last_ms": 0, "recv_ms": 0}'):
        assert audio_ages(raw, time.time()) == (None, None), raw


def test_zero_timestamps_do_not_become_1970():
    deliv, cap = audio_ages('{"last_ms": 0, "recv_ms": 1786000000000}', time.time())
    assert cap is None, "a 0 stamp is absent, not the epoch"
    assert deliv is not None


# --- the endpoint and the badge must actually use it --------------------------

def test_soh_status_uses_the_shared_rule_not_its_own_parse():
    src = SERVER.read_text()
    assert "audio_ages(audio.get(dev), now)" in src
    assert not re.search(r'json\.loads\(am\)\.get\("last_ms"\)', src), (
        "the SOH endpoint must not re-derive audio liveness from last_ms")


def test_threshold_comes_from_config_not_a_second_hardcoded_constant():
    src = SERVER.read_text()
    assert "aud_age < cfg.stale_offline_seconds" in src, (
        "share STALE_OFFLINE_SECONDS with the Sensors page so the two cannot drift")
    assert "aud_age < 900" not in src


def test_badge_shows_the_capture_lag_when_it_exceeds_delivery_age():
    html = TEMPLATE.read_text()
    assert "d.cap_age" in html and "behind" in html
    assert "ab.title" in html, "hover should state both clocks explicitly"
