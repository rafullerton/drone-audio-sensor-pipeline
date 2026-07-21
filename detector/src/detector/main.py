"""Detector entrypoint: `python -m detector.main`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal

import os

from .config import Config
from .pipeline import Detector
from .qdepth import DEFAULT_STREAMS, QDepthMonitor


def _quiet_sdk_loggers() -> None:
    """Azure/HTTP SDK loggers emit a line per request at INFO/DEBUG — pure noise
    that dominates Log Analytics ingestion (cost) at scale. App logs stay at the
    configured level; only the chatty libraries are pinned to WARNING."""
    for name in ("azure", "azure.core.pipeline.policies.http_logging_policy",
                 "urllib3", "uamqp", "asyncio"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="detector", description=__doc__)
    p.add_argument("--redis-url")
    p.add_argument("--source-stream")
    p.add_argument("--primary-mode", choices=["auto", "real", "mock"])
    p.add_argument("--threshold", type=float)
    p.add_argument("--log-level")
    return p.parse_args(argv)


def _apply(cfg: Config, args: argparse.Namespace) -> None:
    if args.redis_url:
        cfg.redis.url = args.redis_url
    if args.source_stream:
        cfg.redis.source_stream = args.source_stream
    if args.primary_mode:
        cfg.primary.mode = args.primary_mode
    if args.threshold is not None:
        cfg.gate.threshold = args.threshold
    if args.log_level:
        cfg.log_level = args.log_level


async def _publish_gate_config(cfg: Config) -> None:
    """Publish the live AE gate config to Redis so the admin pipeline page can
    show the quad detector's values (issue #175). Keyed by model so the 16k/OWA
    detectors don't clobber the quad (angels-envy) entry. Best-effort."""
    import json
    import time
    import redis.asyncio as aioredis
    r = aioredis.from_url(cfg.redis.url, decode_responses=True)
    try:
        await r.set(f"detector:config:{cfg.model_name}", json.dumps({
            "model": cfg.model_name,
            "threshold": cfg.gate.threshold,
            "min_seconds_over": cfg.gate.min_seconds_over,
            "suppression_window_seconds": cfg.gate.suppression_window_seconds,
            "rms_floor_dbfs": cfg.gate.rms_floor_dbfs,
            "source_stream": cfg.redis.source_stream,
            "updated_ms": int(time.time() * 1000),
        }))
    except Exception as e:  # noqa: BLE001 — never let observability kill startup
        logging.getLogger("detector").warning("gate-config publish skipped: %s", e)
    finally:
        await r.aclose()


async def _amain(cfg: Config) -> None:
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    _quiet_sdk_loggers()
    det = Detector(cfg)
    await det.start()
    await _publish_gate_config(cfg)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    # Queue-depth observability: one always-on emitter for the whole pipeline.
    streams = tuple(s.strip() for s in os.environ.get(
        "DETECTOR_QDEPTH_STREAMS", ",".join(DEFAULT_STREAMS)).split(",") if s.strip())
    qmon = QDepthMonitor(cfg.redis.url, streams,
                         interval_s=int(os.environ.get("DETECTOR_QDEPTH_INTERVAL_S", "30")))
    qtask = asyncio.create_task(qmon.run(stop))
    try:
        await det.run(stop)
    finally:
        stop.set()
        await asyncio.gather(qtask, return_exceptions=True)
        await det.close()


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    cfg = Config()
    _apply(cfg, args)
    asyncio.run(_amain(cfg))


if __name__ == "__main__":
    main()
