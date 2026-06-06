"""Ganon validator — stage 2 of the two-stage cascade.

Consumes AE candidates from ``detection_candidates``, runs Ganon v4 (spectrogram
template-matching, a different modality from the YAMNet-based AE) on the native
audio, and publishes only confirmed detections to ``detections``. Ganon is
CPU-heavy and slow, so this runs as its own service with bounded concurrency and
scales independently of the fast AE detector — candidate volume is far lower
than burst volume, so a small Ganon fleet keeps up.

    detection_candidates ──▶ validator (Ganon v4) ──confirm──▶ detections
"""

__version__ = "0.1.0"
