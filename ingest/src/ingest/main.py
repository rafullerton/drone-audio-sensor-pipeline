"""Uvicorn entrypoint: `python -m ingest.main` (or uvicorn ingest.app:create_app)."""

from __future__ import annotations

import logging
import os

import uvicorn

from .app import create_app
from .config import Config
from .deps import build_all

_cfg = Config()
# Build the registry-backed resolver + enrollment from config (both None unless
# COSMOS_ENDPOINT / ENROLLMENT_ENABLED are set — verification stays inert then).
# A misconfig MUST NOT take ingest down: on any failure, run INERT (unsigned),
# exactly as before, so audio ingestion keeps working.
try:
    _resolver, _enrollment, _soh_history, _detections, _mag_anomalies = build_all(_cfg)
except Exception as exc:  # noqa: BLE001 — fail safe, never crash startup
    logging.getLogger("ingest.main").error(
        "device-signing deps disabled (%s); running inert/unsigned", exc)
    _resolver, _enrollment, _soh_history, _detections, _mag_anomalies = (
        None, None, None, None, None)
app = create_app(cfg=_cfg, resolver=_resolver, enrollment=_enrollment,
                 soh_history=_soh_history, detections_container=_detections,
                 mag_anomalies_container=_mag_anomalies)


def main() -> None:
    uvicorn.run(
        app,
        host=os.environ.get("INGEST_HOST", "0.0.0.0"),
        port=int(os.environ.get("INGEST_PORT", "8080")),
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":
    main()
