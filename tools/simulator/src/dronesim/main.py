"""CLI entrypoint for the fleet simulator.

Environment variables (prefix ``SIM_``) set defaults; the flags below override
them. Run ``python -m dronesim.main --help`` for the full list.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal

from .config import Config
from .fleet import Fleet


def _build_config(args: argparse.Namespace) -> Config:
    cfg = Config()
    if args.fleet_size is not None:
        cfg.fleet.size = args.fleet_size
    if args.cadence is not None:
        cfg.fleet.cadence_s = args.cadence
    if args.drone_mode is not None:
        cfg.fleet.drone_mode = args.drone_mode
    if args.duration is not None:
        cfg.fleet.duration_s = args.duration
    if args.real_clips is not None:
        cfg.audio.real_clip_dir = args.real_clips
    if args.redis_url is not None:
        cfg.redis.url = args.redis_url
    if args.stream is not None:
        cfg.redis.stream_key = args.stream
    if args.mgmt_mode is not None:
        cfg.management.mode = args.mgmt_mode
    return cfg


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="dronesim", description=__doc__)
    p.add_argument("--fleet-size", type=int, help="number of simulated devices")
    p.add_argument("--cadence", type=float, help="seconds between burst cycles")
    p.add_argument(
        "--drone-mode",
        choices=["round_robin", "random", "all_noise", "all_drone"],
        help="how drone events are scheduled",
    )
    p.add_argument("--duration", type=float, help="run seconds then stop (0=forever)")
    p.add_argument("--real-clips", help="directory of real drone .wav clips")
    p.add_argument("--redis-url", help="redis[s]://[:password@]host:port/db")
    p.add_argument("--stream", help="redis stream key (default audio_bursts)")
    p.add_argument(
        "--mgmt-mode",
        choices=["local", "iothub"],
        help="management plane: local stub or real IoT Hub",
    )
    p.add_argument("--log-level", default=None)
    return p.parse_args(argv)


async def _amain(cfg: Config) -> None:
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # The azure-iot-device MQTT client floods logs (connect/disconnect churn) and
    # buries our own lines + inflates Log Analytics. Quiet it to WARNING.
    for noisy in ("azure.iot", "azure.cosmos", "paho", "uamqp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    fleet = Fleet(cfg)
    await fleet.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover (Windows)
            pass

    runner = asyncio.create_task(fleet.run())
    stopper = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        runner.cancel()
        try:
            await runner
        except asyncio.CancelledError:
            pass
        await fleet.close()


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    cfg = _build_config(args)
    if args.log_level:
        cfg.log_level = args.log_level
    asyncio.run(_amain(cfg))


if __name__ == "__main__":
    main()
