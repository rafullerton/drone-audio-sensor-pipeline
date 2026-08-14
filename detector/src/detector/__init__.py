"""Drone detector — stage 1 of the two-stage cascade.

Angels Envy (YAMNet head, clean) scores every 5-second burst off the Redis
``audio_bursts`` stream and applies a seconds-over-threshold gate with per-device
suppression. When the gate fires, the burst (audio + AE evidence) is published as
a *candidate* to ``detection_candidates`` for the GANON validator.

The detector is deliberately cheap and fast so it keeps up with ingest; the
expensive, slow validator second opinion runs in a separate, independently-scaled
service (``validator/``) on the much smaller candidate volume.

AE prefers 16 kHz audio (YAMNet's native rate); if only the 8 kHz stream is
available it consumes that and the AE adapter upsamples to 16 kHz.
"""

__version__ = "0.1.0"
