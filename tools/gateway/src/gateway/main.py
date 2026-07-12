"""Entrypoint: ``PYTHONPATH=src python -m gateway.main`` (or via the Docker image).

Uses uvicorn with uvloop + httptools (from uvicorn[standard]) for the lowest
event-loop + HTTP-parse latency.
"""
from __future__ import annotations

import uvicorn

from .app import create_app
from .config import Config


def main() -> None:
    cfg = Config()
    uvicorn.run(
        create_app(cfg),
        host="0.0.0.0",
        port=cfg.port,
        log_level=cfg.log_level.lower(),
        loop="uvloop",
        http="httptools",
        access_log=False,        # one less syscall per request; metrics cover counts
    )


if __name__ == "__main__":
    main()
