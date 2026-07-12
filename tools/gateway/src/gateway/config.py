"""Gateway configuration (env prefix ``GATEWAY_``).

The middle-man relay between a phone fleet and the pipeline's ``ingest``. The
*only* place the high-value upstream pipeline token lives; phones hold their own
(revocable) inbound tokens, so a compromised phone never exposes the pipeline
credential.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field

log = logging.getLogger("gateway.config")


def _env(name: str, default: str) -> str:
    return os.environ.get(f"GATEWAY_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, str(default)).lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    # ---- Upstream pipeline (the ONLY place the pipeline credential lives) ----
    upstream_url: str = field(default_factory=lambda: _env("UPSTREAM_URL", ""))
    upstream_token: str = field(default_factory=lambda: _env("UPSTREAM_TOKEN", ""))
    verify_tls: bool = field(default_factory=lambda: _env_bool("VERIFY_TLS", True))
    upstream_timeout_s: float = field(default_factory=lambda: _env_float("UPSTREAM_TIMEOUT_S", 20.0))

    # ---- Inbound auth (phone -> gateway) ----
    # Same owner model as ingest: {token: owner}, owner = exact id | PREFIX-* | '*'.
    # A phone's token only authorizes POSTs whose x-device-id matches its owner, so
    # a leaked phone token can't spoof another device even at the gateway. Empty =
    # OPEN (only for a trusted private VPC / dev).
    inbound_tokens_raw: str = field(default_factory=lambda: _env("INBOUND_TOKENS", ""))
    inbound_tokens: dict = field(default_factory=dict)

    # Only relay device ids under this prefix (matches the upstream PREFIX-* token's
    # scope — fail fast and refuse to relay foreign ids). Empty = any.
    device_prefix: str = field(default_factory=lambda: _env("DEVICE_PREFIX", ""))

    # ---- Bounded buffer + relay workers (latency/resilience) ----
    # The queue absorbs brief upstream blips for the whole fleet. drop-oldest when
    # full (audio is ephemeral — staying current beats delivering every burst).
    queue_max: int = field(default_factory=lambda: _env_int("QUEUE_MAX", 1000))
    workers: int = field(default_factory=lambda: _env_int("WORKERS", 16))
    max_retries: int = field(default_factory=lambda: _env_int("MAX_RETRIES", 4))
    backoff_base_s: float = field(default_factory=lambda: _env_float("BACKOFF_BASE_S", 0.25))
    backoff_max_s: float = field(default_factory=lambda: _env_float("BACKOFF_MAX_S", 15.0))
    # Warm keep-alive pool to upstream: no per-burst TLS handshake. Keep >= workers
    # so every worker holds a hot connection.
    keepalive_conns: int = field(default_factory=lambda: _env_int("KEEPALIVE_CONNS", 32))
    keepalive_expiry_s: float = field(default_factory=lambda: _env_float("KEEPALIVE_EXPIRY_S", 90.0))

    max_body_bytes: int = field(default_factory=lambda: _env_int("MAX_BODY_BYTES", 2_000_000))
    port: int = field(default_factory=lambda: _env_int("PORT", 8080))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))

    def __post_init__(self) -> None:
        tokens: dict[str, str] = {}
        if self.inbound_tokens_raw:
            try:
                for tok, owner in json.loads(self.inbound_tokens_raw).items():
                    if tok:
                        tokens[str(tok)] = str(owner)
            except (ValueError, AttributeError) as e:
                log.error("GATEWAY_INBOUND_TOKENS is not a valid JSON object: %s", e)
        self.inbound_tokens = tokens
