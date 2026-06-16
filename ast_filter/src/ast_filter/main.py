"""AST voice-filter entrypoint: `python -m ast_filter.main`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal

from .config import Config
from .pipeline import AstFilter


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="ast_filter", description=__doc__)
    p.add_argument("--redis-url")
    p.add_argument("--source-stream")
    p.add_argument("--verdict-prefix", help="Redis key prefix for the per-burst voice verdict")
    p.add_argument("--voice-mode", choices=["auto", "real", "mock"])
    p.add_argument("--threshold", type=float)
    p.add_argument("--log-level")
    return p.parse_args(argv)


def _apply(cfg: Config, args: argparse.Namespace) -> None:
    if args.redis_url:
        cfg.redis.url = args.redis_url
    if args.source_stream:
        cfg.redis.source_stream = args.source_stream
    if args.verdict_prefix:
        cfg.redis.verdict_prefix = args.verdict_prefix
    if args.voice_mode:
        cfg.voice.mode = args.voice_mode
    if args.threshold is not None:
        cfg.voice.threshold = args.threshold
    if args.log_level:
        cfg.log_level = args.log_level


async def _amain(cfg: Config) -> None:
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # Pin chatty SDK/HTTP loggers to WARNING (Log Analytics ingestion cost).
    for _n in ("azure", "azure.core.pipeline.policies.http_logging_policy",
               "urllib3", "uamqp"):
        logging.getLogger(_n).setLevel(logging.WARNING)
    flt = AstFilter(cfg)
    await flt.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    try:
        await flt.run(stop)
    finally:
        await flt.close()


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    cfg = Config()
    _apply(cfg, args)
    asyncio.run(_amain(cfg))


if __name__ == "__main__":
    main()
