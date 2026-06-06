"""Review entrypoint: `python -m review.main` (or uvicorn review.server:create_app)."""

from __future__ import annotations

import os

import uvicorn

from .config import Config
from .server import create_app

app = create_app()


def main() -> None:
    cfg = Config()
    uvicorn.run(app, host=cfg.host, port=cfg.port,
                log_level=os.environ.get("LOG_LEVEL", "info").lower())


if __name__ == "__main__":
    main()
