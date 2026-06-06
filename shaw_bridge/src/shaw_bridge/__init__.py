"""Shaw live-data bridge.

Pulls live audio for the Argos SH-series sensors from the **QST API**
(Keycloak client-credentials → ``/api/stream/audio``) and feeds it into the
Azure pipeline exactly like a real phone would:

  * **data plane** — chops each station's audio into 5-second FLAC bursts and
    POSTs them to the audio **ingest** (HTTPS → Redis ``audio_bursts``), tagged
    ``origin=argos`` under ``ARGOS-SHAW-SH###`` device ids.
  * **management plane** — each station is a real **IoT Hub** device identity
    (registered with ``origin=argos``); the bridge sends synthesized
    state-of-health telemetry and honors C2D commands.

This is the Azure analog of the GCP ``scripts/argos_live_pull`` path, but pulls
the QST API directly instead of Argos Pub/Sub + GCS — so it has no GCP
dependency. The audio is **real Argos sensor data**, not simulated; the
``argos`` origin keeps it distinct from the ``sim`` phone fleet and the 30-day
detection retention (vs sim's 1h) applies.
"""

__version__ = "0.1.0"
