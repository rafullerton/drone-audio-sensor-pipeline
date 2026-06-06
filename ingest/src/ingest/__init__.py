"""Audio ingest service.

The data-plane entry point for real phones. Phones can't reach Redis directly
(it lives in the VNet, and they're on cellular), so they POST 5-second FLAC
bursts over HTTPS to this service, which authenticates the device and writes
the burst to the Redis ``audio_bursts`` stream — the exact same schema the
simulator XADDs directly. From there the resampler, archiver, and detector
consume it unchanged.

    phone ──HTTPS POST /v1/bursts──▶ ingest ──XADD──▶ audio_bursts (Redis)

This closes the loop the simulator shortcut: the simulator writes Redis
directly (trusted context); production phones go through this shim.
"""

__version__ = "0.1.0"
