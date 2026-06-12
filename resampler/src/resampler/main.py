"""Resampler entrypoint.

Loop: read 16 kHz bursts from the source consumer group, downsample each to the
target rate, republish to the 8 kHz stream preserving metadata, then ack.

The republished entry keeps every source field and overrides:
  sample_rate -> target rate
  audio       -> resampled FLAC
and adds:
  source_rate -> original rate (so 8k consumers know the provenance)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal

from .config import Config
from .resample import downsample_flac
from .stream import StreamPump

log = logging.getLogger("resampler")


class Resampler:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._pump = StreamPump(cfg)
        self._count = 0

    async def start(self) -> None:
        await self._pump.connect()
        log.info("resampler up: target=%dHz quality=%s", self._cfg.target_rate, self._cfg.quality)

    def _transform(self, fields: dict) -> dict:
        sr_hint = int(fields[b"sample_rate"]) if fields.get(b"sample_rate") else None
        flac, src_rate, _n = downsample_flac(
            fields[b"audio"], self._cfg.target_rate, self._cfg.quality,
            codec=fields.get(b"codec", b"flac").decode(errors="replace"),
            sample_rate_hint=sr_hint,
        )
        new = dict(fields)  # carry device_id, session_id, seq, captured_ms, lat/lon, site, origin...
        new[b"sample_rate"] = str(self._cfg.target_rate).encode()
        new[b"source_rate"] = str(src_rate).encode()
        # The output is always clean soundfile-written FLAC; mark it so the 8k
        # consumers (review) don't try the phone-FLAC path.
        new[b"codec"] = b"flac"
        new[b"audio"] = flac
        return new

    async def _process(self, msg_id: bytes, fields: dict) -> tuple[bytes, dict]:
        # CPU transform ONLY (no publish) — run() batches the XADDs into one
        # pipelined round-trip via publish_many.
        new_fields = await asyncio.to_thread(self._transform, fields)
        return msg_id, new_fields

    async def run(self, stop: asyncio.Event) -> None:
        stop_task = asyncio.ensure_future(stop.wait())
        while not stop.is_set():
            read_task = asyncio.ensure_future(self._pump.read())
            await asyncio.wait({read_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            if stop.is_set():
                read_task.cancel()
                try:
                    await read_task
                except asyncio.CancelledError:
                    pass
                break
            batch = read_task.result()
            if not batch:
                continue
            # Resample concurrently (CPU work runs in threads), preserve order
            # isn't required since each entry is independent.
            results = await asyncio.gather(
                *(self._process(mid, f) for mid, f in batch), return_exceptions=True
            )
            ok = [r for r in results if isinstance(r, tuple)]
            errs = [r for r in results if isinstance(r, Exception)]
            for e in errs:
                log.error("resample failed (will redeliver): %s", e)
            # Publish BEFORE ack: a publish failure leaves the entries unacked so
            # they redeliver. publish_many pipelines all XADDs into one round-trip
            # (was one XADD per burst — a round-trip flood on the C1 Redis).
            if ok:
                await self._pump.publish_many([nf for _, nf in ok])
                await self._pump.ack([mid for mid, _ in ok])
            self._count += len(ok)
            log.info(
                "resampled %d bursts -> %s (total %d)%s",
                len(ok),
                self._cfg.dest_stream,
                self._count,
                f" [{len(errs)} errors]" if errs else "",
            )

    async def close(self) -> None:
        await self._pump.close()


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="resampler", description=__doc__)
    p.add_argument("--redis-url")
    p.add_argument("--source-stream")
    p.add_argument("--dest-stream")
    p.add_argument("--target-rate", type=int)
    p.add_argument("--quality", choices=["QQ", "LQ", "MQ", "HQ", "VHQ"])
    p.add_argument("--log-level", default=None)
    return p.parse_args(argv)


def _apply(cfg: Config, args: argparse.Namespace) -> None:
    if args.redis_url:
        cfg.redis_url = args.redis_url
    if args.source_stream:
        cfg.source_stream = args.source_stream
    if args.dest_stream:
        cfg.dest_stream = args.dest_stream
    if args.target_rate:
        cfg.target_rate = args.target_rate
    if args.quality:
        cfg.quality = args.quality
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
    r = Resampler(cfg)
    await r.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    try:
        await r.run(stop)
    finally:
        await r.close()


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    cfg = Config()
    _apply(cfg, args)
    asyncio.run(_amain(cfg))


if __name__ == "__main__":
    main()
