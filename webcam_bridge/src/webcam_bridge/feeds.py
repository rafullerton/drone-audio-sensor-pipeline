"""Public webcam feed roster.

Each entry is a live stream that carries an audio track, mapped to a synthetic
sensor device id + position + site label (the role the Shaw ``locations`` roster
plays for SH stations). The bridge runs one thread per feed. Add more public
audio webcams here.

Device-id convention: ``WEBCAM-<SITE>`` (origin=webcam), distinct from the Shaw
``ARGOS-SHAW-SH###`` sensors and the ``DRONE-SENSOR-*`` sim fleet.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Feed:
    device_id: str
    url: str
    lat: float
    lon: float
    site: str


# device_id -> Feed
FEEDS: dict[str, Feed] = {
    # NOTE: the originally-requested SeeJH "Jackson Hole Town Square" cam
    # (YouTube 1EiC9bvVGnk) was dropped — its stream carries an audio track but
    # it is effectively muted (~-90 dB, digital silence as of 2026-06-06), so it
    # produced silent bursts. Replaced with an audio-bearing feed.
    "WEBCAM-PANAMA-FEEDER": Feed(
        device_id="WEBCAM-PANAMA-FEEDER",
        # Cornell Lab / Canopy Lodge "Panama Fruit Feeder Cam" — loud, constant
        # rainforest/birdsong (verified live audio, ~-43 dB peak). Good broadband
        # test signal.
        url="https://www.youtube.com/watch?v=WtoxxHADnGk",
        lat=8.603800,
        lon=-80.123700,
        site="WEBCAM - Panama Fruit Feeder, Canopy Lodge (Cornell live)",
    ),
}


def resolve_feeds(selector: str) -> list[Feed]:
    """Feeds named in ``selector`` (comma-separated device ids), or all of them."""
    if selector.strip():
        ids = [s.strip() for s in selector.split(",") if s.strip()]
        return [FEEDS[i] for i in ids if i in FEEDS]
    return list(FEEDS.values())
