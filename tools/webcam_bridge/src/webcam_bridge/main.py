"""Webcam bridge entrypoint: one bridge thread per public webcam feed.

    python -m webcam_bridge.main                       # whole feed roster
    WEBCAM_FEEDS=WEBCAM-JACKSON-HOLE python -m webcam_bridge.main
    WEBCAM_MOCK_AUDIO=true python -m webcam_bridge.main   # synthetic audio
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading

from .bridge import FeedBridge
from .config import Config
from .feeds import resolve_feeds
from .ingest_client import IngestClient
from .soh import SohSynth

log = logging.getLogger("webcam")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="webcam_bridge", description=__doc__)
    p.add_argument("--feeds", help="comma-separated feed device-ids (overrides roster)")
    p.add_argument("--ingest-url")
    p.add_argument("--mock-audio", action="store_true")
    p.add_argument("--mgmt-mode", choices=["local", "iothub"])
    p.add_argument("--log-level", default=None)
    args = p.parse_args(argv)

    cfg = Config()
    if args.feeds:
        cfg.feed.feeds = args.feeds
    if args.ingest_url:
        cfg.ingest.url = args.ingest_url
    if args.mock_audio:
        cfg.mock_audio = True
    if args.mgmt_mode:
        cfg.management.mode = args.mgmt_mode
    if args.log_level:
        cfg.log_level = args.log_level

    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    feeds = resolve_feeds(cfg.feed.feeds)
    if not feeds:
        raise SystemExit(f"no feeds matched WEBCAM_FEEDS={cfg.feed.feeds!r}; see feeds.py")
    ingest = IngestClient(cfg)
    soh = SohSynth(origin=cfg.origin)
    log.info("starting webcam bridge for %d feed(s) -> %s (mock=%s)",
             len(feeds), cfg.ingest.url, cfg.mock_audio)

    stop = threading.Event()
    threads: list[threading.Thread] = []
    for feed in feeds:
        b = FeedBridge(cfg, feed, ingest, soh)
        t = threading.Thread(target=b.run, args=(stop,), name=b.device_id, daemon=True)
        t.start()
        threads.append(t)

    def _stop(*_):
        log.info("stopping bridge")
        stop.set()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    try:
        while not stop.is_set():
            stop.wait(1.0)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=5)


if __name__ == "__main__":
    main()
