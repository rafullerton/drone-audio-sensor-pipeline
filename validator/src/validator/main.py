"""Validator entrypoint: `python -m validator.main`."""

from __future__ import annotations

import argparse
import asyncio

from .config import Config
from .pipeline import amain


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="validator", description=__doc__)
    p.add_argument("--redis-url")
    p.add_argument("--ganon-mode", choices=["auto", "real", "mock"])
    p.add_argument("--ganon-cmd")
    p.add_argument("--confirm-correlation", type=float)
    p.add_argument("--max-concurrency", type=int)
    p.add_argument("--log-level")
    return p.parse_args(argv)


def _apply(cfg: Config, args: argparse.Namespace) -> None:
    if args.redis_url:
        cfg.redis.url = args.redis_url
    if args.ganon_mode:
        cfg.ganon.mode = args.ganon_mode
    if args.ganon_cmd:
        cfg.ganon.cmd = args.ganon_cmd
    if args.confirm_correlation is not None:
        cfg.ganon.confirm_correlation = args.confirm_correlation
    if args.max_concurrency is not None:
        cfg.max_concurrency = args.max_concurrency
    if args.log_level:
        cfg.log_level = args.log_level


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    cfg = Config()
    _apply(cfg, args)
    asyncio.run(amain(cfg))


if __name__ == "__main__":
    main()
