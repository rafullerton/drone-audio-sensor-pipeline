"""Archiver entrypoint.

Loop:
  1. read a batch of bursts from the Redis consumer group
  2. add them to per-device hour buckets
  3. periodically flush buckets whose window has elapsed:
       package -> upload (FLAC + manifest) -> ACK the bucket's stream ids
  4. on shutdown, flush everything still open

ACK happens only after a durable upload, so a crash redelivers unflushed
bursts instead of dropping them.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal

from .batcher import Batcher
from .blobstore import BlobStore
from .config import Config
from .consumer import StreamConsumer
from .packager import HourBucket, package

log = logging.getLogger("archiver")


class Archiver:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._consumer = StreamConsumer(cfg)
        self._batcher = Batcher(cfg)
        self._blob = BlobStore(cfg)

    async def start(self) -> None:
        await self._consumer.connect()
        # Blob SDK is sync; connect off the event loop.
        await asyncio.to_thread(self._blob.connect)
        log.info(
            "archiver up: window=%ss container=%s",
            self._cfg.batch.window_seconds,
            self._cfg.blob.container,
        )

    async def _flush(self, buckets: list[HourBucket]) -> None:
        for bucket in buckets:
            if not bucket.bursts:
                continue
            flac, manifest = await asyncio.to_thread(package, bucket)
            await asyncio.to_thread(
                self._blob.write_hour,
                origin=bucket.origin,
                device_id=bucket.device_id,
                hour_key=bucket.hour_key,
                flac=flac,
                manifest=manifest,
            )
            await self._consumer.ack(bucket.msg_ids)
            log.info(
                "flushed %s %s: %d bursts -> %d B (acked %d)",
                bucket.origin,
                f"{bucket.device_id}/{bucket.hour_key}",
                len(bucket.bursts),
                len(flac),
                len(bucket.msg_ids),
            )

    async def run(self, stop: asyncio.Event) -> None:
        last_flush_check = 0.0
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            for msg_id, burst in await self._consumer.read():
                self._batcher.add(burst, msg_id)
            now = loop.time()
            if now - last_flush_check >= self._cfg.batch.flush_check_seconds:
                await self._flush(self._batcher.pop_due())
                last_flush_check = now

    async def close(self) -> None:
        log.info("draining open buckets")
        await self._flush(self._batcher.pop_all())
        await self._consumer.close()
        await asyncio.to_thread(self._blob.close)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="archiver", description=__doc__)
    p.add_argument("--redis-url")
    p.add_argument("--window-seconds", type=int, help="batch window (default 3600 = 1h)")
    p.add_argument("--connection-string", help="Azure Blob / Azurite connection string")
    p.add_argument("--account-url", help="Azure Blob account URL (uses managed identity)")
    p.add_argument("--container")
    p.add_argument("--log-level", default=None)
    return p.parse_args(argv)


def _apply(cfg: Config, args: argparse.Namespace) -> None:
    if args.redis_url:
        cfg.redis.url = args.redis_url
    if args.window_seconds is not None:
        cfg.batch.window_seconds = args.window_seconds
    if args.connection_string:
        cfg.blob.connection_string = args.connection_string
    if args.account_url:
        cfg.blob.account_url = args.account_url
    if args.container:
        cfg.blob.container = args.container
    if args.log_level:
        cfg.log_level = args.log_level


async def _amain(cfg: Config) -> None:
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # The Azure SDK logs every HTTP request/response at INFO — far too noisy.
    logging.getLogger("azure").setLevel(logging.WARNING)
    arch = Archiver(cfg)
    await arch.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    try:
        await arch.run(stop)
    finally:
        await arch.close()


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    cfg = Config()
    _apply(cfg, args)
    asyncio.run(_amain(cfg))


if __name__ == "__main__":
    main()
