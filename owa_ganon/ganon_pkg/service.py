#!/usr/bin/env python3
"""
Warm GANON v4 validator service.

Loads the detector ONCE (configs + template bank + RandomForest), then consumes a
Redis stream of candidate audio bursts and runs GANON **in-process per candidate**
-- no subprocess, no per-call reload. This is what turns ~1.5 s/candidate (the
spawn-the-CLI path) into the ~0.3 s warm compute, so a min-instances=1 container
actually pays off.

Detection science is identical to the CLI (same config drives both). Set
GANON_MATCH_DTYPE=float64 to reproduce the original numerics bit-for-bit.

Environment
-----------
  REDIS_URL               redis connection (default redis://localhost:6379/0)
  GANON_STREAM            input stream key (default: detection_candidates)
  GANON_GROUP             consumer group; if set, uses XREADGROUP + XACK
  GANON_CONSUMER          consumer name (default: hostname)
  GANON_RESULT_STREAM     optional output stream; XADDs a result per candidate
  GANON_CONFIG            GANON main config JSON
  GANON_DETECTION_CONFIG  detection config JSON (sets tp_model_bundle_path)
  GANON_TEMPLATE_BANK     .npz template bank
  GANON_MODULE_ROOT       project module root (default: .)
  GANON_OUTPUT_DIR        optional dir to also write summary JSONs
  GANON_BLOCK_MS          XREAD block timeout ms (default: 5000)

Requires redis-py (`pip install redis`). The audio field must be binary FLAC, so
the client is created with decode_responses=False.
"""
from __future__ import annotations

import os
import socket
import time


def _env(key: str, default: str | None = None) -> str | None:
    return os.environ.get(key, default)


def main() -> int:
    import redis  # redis-py; runtime dep for the service only
    from ganon_cli_v4 import GanonDetector
    from flac_source import burst_fields_to_signal

    det = GanonDetector(
        config=_env("GANON_CONFIG"),
        detection_config=_env("GANON_DETECTION_CONFIG"),
        template_bank=_env("GANON_TEMPLATE_BANK"),
        module_root=_env("GANON_MODULE_ROOT", "."),
    )

    url = _env("REDIS_URL", "redis://localhost:6379/0")
    stream = _env("GANON_STREAM", "detection_candidates")
    group = _env("GANON_GROUP")
    consumer = _env("GANON_CONSUMER", socket.gethostname())
    result_stream = _env("GANON_RESULT_STREAM")
    out_dir = _env("GANON_OUTPUT_DIR")
    block_ms = int(_env("GANON_BLOCK_MS", "5000"))

    r = redis.from_url(url)  # decode_responses defaults to False -> binary-safe for FLAC
    print(f"[GANON-SVC] warm; stream={stream!r} group={group or '-'} "
          f"consumer={consumer!r} result={result_stream or '-'}", flush=True)

    if group:
        try:
            r.xgroup_create(stream, group, id="0", mkstream=True)
        except redis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    cursor = "$"
    while True:
        if group:
            resp = r.xreadgroup(group, consumer, {stream: ">"}, count=16, block=block_ms)
        else:
            resp = r.xread({stream: cursor}, count=16, block=block_ms)
        if not resp:
            continue
        _key, entries = resp[0]
        for entry_id, fields in entries:
            eid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
            cursor = eid
            try:
                signal, fs, start_time, duration, station, network, channel = \
                    burst_fields_to_signal(fields)
                t0 = time.perf_counter()
                res = det.detect(
                    signal, fs, start_time=start_time, duration=duration,
                    station=station, network=network, channel=channel,
                    output_dir=out_dir,
                )
                dt_ms = (time.perf_counter() - t0) * 1000.0
                verdict = "CONFIRM" if res["fired"] else "reject"
                print(f"[GANON-SVC] {eid} dev={station!r} {verdict} "
                      f"corr={res['correlation']:.3f} prob_tp={res['prob_tp']} "
                      f"({dt_ms:.0f}ms)", flush=True)
                if result_stream:
                    r.xadd(result_stream, {
                        "candidate_id": eid,
                        "device_id": station,
                        "confirmed": "1" if res["fired"] else "0",
                        "ganon_correlation": f"{res['correlation']:.6f}",
                        "prob_tp": "" if res["prob_tp"] is None else f"{res['prob_tp']:.6f}",
                        "validator": "ganon-v4",
                    })
            except Exception as e:  # never let one bad entry kill the loop
                print(f"[GANON-SVC] {eid} ERROR: {e}", flush=True)
            finally:
                if group:
                    r.xack(stream, group, entry_id)


if __name__ == "__main__":
    raise SystemExit(main())
