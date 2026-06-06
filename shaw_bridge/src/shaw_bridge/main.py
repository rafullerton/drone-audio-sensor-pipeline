"""Shaw bridge entrypoint: discover stations, run one bridge thread each.

    python -m shaw_bridge.main                 # all SH stations from QST
    SHAW_STATIONS=SH002,SH006 python -m shaw_bridge.main
    SHAW_MOCK_AUDIO=true python -m shaw_bridge.main   # synthetic audio, no QST
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading

from .bridge import StationBridge
from .config import Config
from .ingest_client import IngestClient
from .locations import STATIONS
from .qst import QstClient
from .soh import SohSynth

log = logging.getLogger("shaw")


def _resolve_stations(cfg: Config, qst: QstClient | None) -> list[str]:
    if cfg.pull.stations.strip():
        return [s.strip().upper() for s in cfg.pull.stations.split(",") if s.strip()]
    if cfg.mock_audio or qst is None:
        return sorted(STATIONS.keys())
    try:
        live = qst.list_stations()
        log.info("QST reports %d SH stations", len(live))
        return live
    except Exception as e:
        log.warning("QST station list failed (%s); using full roster", e)
        return sorted(STATIONS.keys())


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="shaw_bridge", description=__doc__)
    p.add_argument("--stations", help="comma-separated SH ids (overrides discovery)")
    p.add_argument("--ingest-url")
    p.add_argument("--mock-audio", action="store_true")
    p.add_argument("--mgmt-mode", choices=["local", "iothub"])
    p.add_argument("--log-level", default=None)
    args = p.parse_args(argv)

    cfg = Config()
    if args.stations:
        cfg.pull.stations = args.stations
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

    qst = None
    if not cfg.mock_audio:
        if not cfg.qst.configured():
            raise SystemExit(
                "QST creds missing — set QST_KC_URL/REALM/CLIENT_ID/CLIENT_SECRET/API_BASE "
                "(see .env.example), or run with --mock-audio."
            )
        qst = QstClient(cfg.qst)

    stations = _resolve_stations(cfg, qst)
    ingest = IngestClient(cfg)
    soh = SohSynth()
    log.info("starting Shaw bridge for %d stations -> %s (mock=%s)", len(stations), cfg.ingest.url, cfg.mock_audio)

    stop = threading.Event()
    threads: list[threading.Thread] = []
    for short in stations:
        b = StationBridge(cfg, short, qst, ingest, soh)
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
