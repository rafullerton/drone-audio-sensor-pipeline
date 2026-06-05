"""Drone audio sensor fleet simulator (Azure).

Simulates a fleet of dedicated-device sensor phones:

  * **Management plane — Azure IoT Hub.** Each simulated device is an IoT Hub
    device identity. It publishes state-of-health telemetry and honors
    cloud-to-device commands (e.g. remote wipe / set-state).
  * **Data plane — Redis Streams.** Each device encodes 5-second, 16 kHz mono
    audio bursts as FLAC and ``XADD``s them to a Redis stream. The data is
    memory-only: the stream is length-trimmed and never persisted.

The two planes are deliberately independent — IoT Hub never carries audio, and
Redis never carries device identity — mirroring the production split.
"""

__version__ = "0.1.0"
