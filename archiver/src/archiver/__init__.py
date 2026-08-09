"""Hourly audio archiver.

A second, independent consumer of the Redis ``audio_bursts`` stream (its own
consumer group, so it never competes with the detector). It durably stages each
kept burst before Redis ACK, then batches one hour of audio per device into an
immutable FLAC revision selected by a conditional JSON manifest commit pointer:

  * ``sim/...``  — simulator-originated audio. A dedicated storage lifecycle
    rule tiers this to Cold and deletes it after 48h, so cost can be proven
    without accumulating spend.
  * ``prod/...`` — real device audio. The production lifecycle tiers it
    Hot -> Cool -> Archive.

The hourly commit is serialized per device-hour and content-addressed, so
overlapping revisions merge rather than overwrite one another and partial
FLAC/manifest publication retries do not duplicate PCM.
"""

__version__ = "0.1.0"
