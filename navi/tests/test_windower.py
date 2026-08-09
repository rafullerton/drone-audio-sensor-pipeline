from unittest.mock import patch

import numpy as np

from navi.windower import Windower


def _burst(start_epoch: float):
    sample_rate = 10.0
    samples = np.ones(50, dtype=np.float32)
    return samples, sample_rate, start_epoch, 5.0, "MV11A", "MV", "BHZ"


def test_delayed_live_bursts_survive_empty_poll_eviction() -> None:
    """Capture latency must not make an actively arriving station look idle."""

    wall_start = 1_786_295_600.0
    capture_start = wall_start - 1_800.0
    windower = Windower(window_s=150, hop_s=60, min_window_s=150)

    window = None
    for index, capture_offset in enumerate((0.0, 50.0, 100.0, 145.0)):
        wall_now = wall_start + index * 10.0
        with patch("navi.windower.time.time", return_value=wall_now):
            window = windower.add("MV11A", _burst(capture_start + capture_offset))
        windower.evict_idle(wall_now + 6.0)

    assert window is not None
    assert window[4] == "MV11A"
    assert window[3] == 150.0


def test_wall_clock_idle_station_is_still_evicted() -> None:
    wall_now = 1_786_295_600.0
    windower = Windower(window_s=150, hop_s=60, min_window_s=150)

    with patch("navi.windower.time.time", return_value=wall_now):
        windower.add("MV11A", _burst(wall_now - 1_800.0))

    windower.evict_idle(wall_now + 601.0)
    assert "MV11A" not in windower._st
