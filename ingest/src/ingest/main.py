"""Uvicorn entrypoint: `python -m ingest.main` (or uvicorn ingest.app:create_app)."""

from __future__ import annotations

import os

import uvicorn

from .app import create_app

app = create_app()


def main() -> None:
    uvicorn.run(
        app,
        host=os.environ.get("INGEST_HOST", "0.0.0.0"),
        port=int(os.environ.get("INGEST_PORT", "8080")),
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":
    main()
