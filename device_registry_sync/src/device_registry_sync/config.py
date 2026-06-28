"""device_registry_sync configuration (env prefix ``REGISTRY_SYNC_``)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"REGISTRY_SYNC_{name}", default)


@dataclass
class Config:
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    heartbeat_hash: str = field(default_factory=lambda: _env("HEARTBEAT_HASH", "sensors:audio"))
    cosmos_endpoint: str = field(default_factory=lambda: _env("COSMOS_ENDPOINT", ""))
    cosmos_database: str = field(default_factory=lambda: _env("COSMOS_DATABASE", "drone"))
    devices_container: str = field(default_factory=lambda: _env("DEVICES_CONTAINER", "devices"))
