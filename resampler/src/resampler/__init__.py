"""Split-on-receive resampler.

Reads the 16 kHz ``audio_bursts`` stream (its own consumer group), antialias
downsamples each burst to 8 kHz, and republishes to ``audio_bursts_8k`` with the
same metadata. The original 16 kHz stream is untouched — the archiver keeps
storing it for future use — so both rates are offered as first-class streams:

    audio_bursts (16k) ─┬─ archiver  ─▶ blob (16k, kept)
                        └─ resampler ─▶ audio_bursts_8k ─▶ detector (8k)

Downsampling 16k->8k drops the Nyquist to 4 kHz, so a proper low-pass /
polyphase resampler (soxr) is used — plain decimation would alias.
"""

__version__ = "0.1.0"
