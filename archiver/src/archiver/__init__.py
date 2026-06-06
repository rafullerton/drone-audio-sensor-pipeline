"""Hourly audio archiver.

A second, independent consumer of the Redis ``audio_bursts`` stream (its own
consumer group, so it never competes with the detector). It batches one hour of
audio per device into a single FLAC blob plus a JSON manifest, and writes them
to Azure Blob Storage under a provenance-based prefix:

  * ``sim/...``  — simulator-originated audio. A dedicated storage lifecycle
    rule tiers this to Cold and deletes it after 48h, so cost can be proven
    without accumulating spend.
  * ``prod/...`` — real device audio. The production lifecycle tiers it
    Hot -> Cool -> Archive.

Batching into hourly blobs (vs one blob per 5s burst) is the decision that
keeps transaction cost negligible — ~2.6M blobs/yr instead of ~1.9B.
"""

__version__ = "0.1.0"
