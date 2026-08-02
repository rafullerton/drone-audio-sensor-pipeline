"""Embed a sensor's SoH into the hourly archive manifest.

At flush the archiver reads every SoH heartbeat for the hour
(``catalog.read_soh_window``) and attaches them here, so an archived hour is
SELF-DESCRIBING: a cross-cloud blob copy carries the SoH needed to refill a
pipeline, and the audio's own retention (not the ``soh_history`` Cosmos TTL)
governs how long the SoH survives alongside the audio.

Two manifest keys:
  * ``sensor_info`` — a lean header: identity (device/site/origin/sample_rate) plus
    the current state (newest heartbeat, verbatim) so a reader can identify the
    sensor, its location, and basic health at a glance.
  * ``soh_records`` — EVERY heartbeat for the hour, verbatim + chronological (the
    detailed history for maintenance forensics), not a summary.
"""
from __future__ import annotations


def attach_soh(manifest: dict, records: list[dict]) -> dict:
    """Return ``manifest`` with ``sensor_info`` + ``soh_records`` added. ``records``
    are the hour's SoH heartbeats in chronological order. Pure/idempotent:
    re-running on a re-flush replaces both keys with the freshly-queried set."""
    recs = list(records or [])
    latest = recs[-1] if recs else None
    manifest["sensor_info"] = {
        "device_id": manifest.get("device_id"),
        "site": manifest.get("site"),
        "origin": manifest.get("origin"),
        "sample_rate": manifest.get("sample_rate"),
        "soh_record_count": len(recs),
        "first_soh_ms": recs[0].get("captured_ms") if recs else None,
        "last_soh_ms": latest.get("captured_ms") if latest else None,
        # Current state = the newest heartbeat verbatim (location + basic health).
        # Schema-less: whatever the sensor reports (battery/temp/rssi/loc/firmware…).
        "latest": latest,
    }
    manifest["soh_records"] = recs
    return manifest
