"""Ingest configuration (env prefix ``INGEST_``)."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field

log = logging.getLogger("ingest.config")


def _env(name: str, default: str) -> str:
    return os.environ.get(f"INGEST_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


@dataclass
class Config:
    # Data plane (Redis) — same stream the simulator writes.
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    stream_key: str = field(default_factory=lambda: _env("REDIS_STREAM", "audio_bursts"))
    maxlen: int = field(default_factory=lambda: _env_int("REDIS_MAXLEN", 2000))

    # Auth — PER-DEVICE bearer tokens.
    #   INGEST_AUTH_TOKENS = JSON map {token: owner}. A phone's token authorizes
    #     ONLY POSTs whose x-device-id == owner (a leaked phone token can't
    #     impersonate another device). owner "*" is a GATEWAY token valid for any
    #     x-device-id — for fan-out feeders (shaw_bridge/webcam_bridge POST under
    #     many station ids through one process).
    #   INGEST_AUTH_TOKEN = legacy single shared token; folded in as a "*" gateway
    #     token for back-compat. Empty + empty map = auth disabled (dev only).
    auth_token: str = field(default_factory=lambda: _env("AUTH_TOKEN", ""))
    auth_tokens_raw: str = field(default_factory=lambda: _env("AUTH_TOKENS", ""))
    # Built in __post_init__: {token: owner}. Never logged (values are secrets).
    auth_tokens: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        tokens: dict[str, str] = {}
        if self.auth_token:
            tokens[self.auth_token] = "*"  # legacy single token -> gateway
        if self.auth_tokens_raw:
            try:
                for tok, owner in json.loads(self.auth_tokens_raw).items():
                    if tok:
                        tokens[str(tok)] = str(owner)
            except (ValueError, AttributeError) as e:
                log.error("INGEST_AUTH_TOKENS is not a valid JSON object: %s", e)
        self.auth_tokens = tokens

    # Reject absurd payloads early. A 5s 16kHz FLAC burst is ~80-160 KB; cap
    # generously so a misbehaving client can't push huge bodies into Redis.
    max_body_bytes: int = field(default_factory=lambda: _env_int("MAX_BODY_BYTES", 2_000_000))

    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
