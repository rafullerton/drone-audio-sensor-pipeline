"""TAK publisher entrypoint: `python -m tak_publisher.main`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal

from .config import Config
from .pipeline import TakPublisher


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="tak_publisher", description=__doc__)
    p.add_argument("--redis-url")
    p.add_argument("--sink", choices=["drop", "file", "tak"])
    p.add_argument("--file-dir")
    p.add_argument("--tak-host")
    p.add_argument("--log-level")
    return p.parse_args(argv)


def _apply(cfg: Config, args: argparse.Namespace) -> None:
    if args.redis_url:
        cfg.redis.url = args.redis_url
    if args.sink:
        cfg.sink = args.sink
    if args.file_dir:
        cfg.file_dir = args.file_dir
    if args.tak_host:
        cfg.tak.host = args.tak_host
    if args.log_level:
        cfg.log_level = args.log_level


async def _amain(cfg: Config) -> None:
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    pub = TakPublisher(cfg)
    await pub.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    try:
        await pub.run(stop)
    finally:
        await pub.close()


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    cfg = Config()
    _apply(cfg, args)
    asyncio.run(_amain(cfg))


if __name__ == "__main__":
    main()
