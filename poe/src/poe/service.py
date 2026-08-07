#!/usr/bin/env python3
"""Poe — warm streaming GANON detector for the OWA ring.

Modeled on Phantom (validator/ganon_v4_pkg/service.py): load the GANON detector
ONCE (configs + template bank), then consume audio bursts from Redis and run
detection warm **in-process per burst** — no subprocess, no reload. The new drop's
CLI was batch-on-static-data; this keeps its template + settings but streams.

Unlike Phantom (which CONFIRMS quad cascade candidates), Poe runs on RAW OWA
bursts and DIRECT-publishes detections to the `detections` stream — no separate
validator stage — exactly like Thrifty's DirectDetectionPublisher, but
`validator="poe-direct"` and the GANON `local_white` engine instead of YAMNet.

Engine: the burst signal is passed to the local_white pipeline via `preloaded`
(so no WAV file), with configs + template bank reused across bursts (warm).

Environment
-----------
  REDIS_URL             redis (default redis://localhost:6379/0)
  POE_STREAM            input burst stream (default audio_bursts_owa)
  POE_GROUP             consumer group (default poe)
  POE_CONSUMER          consumer name (default hostname)
  DETECTIONS_STREAM     output detections stream (default detections)
  DETECTIONS_MAXLEN     stream trim (default 10000)
  POE_CONFIG            GANON main config (default ganon_pkg/GE_init_local_white_config.json)
  POE_DETECTION_CONFIG  detection config  (default ganon_pkg/SINGLE_STAT_local_white.json)
  POE_TEMPLATE_BANK     npz template bank (default ganon_pkg/template.npz)
  POE_MODULE_ROOT       ganon pkg dir (default /app/ganon_pkg)
  POE_MODEL_NAME        stamped on detections (default poe)
  POE_BLOCK_MS          XREAD block ms (default 5000)
  POE_WINDOW_MODE       window | burst  (default window)
  POE_WINDOW_SECONDS    rolling window length (default 150 = 2.5 min)
  POE_HOP_SECONDS       detect every N new audio-seconds (default 30)
  POE_MIN_WINDOW_SECONDS  don't detect until buffer spans this (default = window)
  POE_SUPPRESS_SECONDS  don't re-publish same station within N s (default 0 = every hop)

A ~5 s OWA burst can never satisfy the detection config's min_duration (20 s), so
per-burst ("burst" mode) always returns clear. Default "window" mode buffers bursts
per station (see poe.windower) and detects on an overlapping window once enough audio
has accrued. "burst" mode is kept for a clean, reversible fallback.

Requires redis-py. The audio field is binary FLAC, so decode_responses=False.
"""
from __future__ import annotations

import logging
import os
import socket
import sys
import time

log = logging.getLogger("poe")


def _env(key: str, default: str | None = None) -> str | None:
    return os.environ.get(key, default)


def _s(fields: dict, key: bytes, default: str = "") -> str:
    v = fields.get(key)
    if v is None:
        return default
    return v.decode() if isinstance(v, (bytes, bytearray)) else str(v)


def _b(fields: dict, key: bytes, default: bytes) -> bytes:
    v = fields.get(key)
    if v is None:
        return default
    return v if isinstance(v, (bytes, bytearray)) else str(v).encode()


class PoeDetector:
    """Warm local_white GANON: load configs + template bank ONCE, then
    ``detect(preloaded)`` per burst (preloaded = the 7-tuple from
    ``flac_source.burst_fields_to_signal``). Returns the pipeline's
    ``list[SummaryCandidate]`` — non-empty == a detection (thresholds already
    applied), same "the gate decision IS the detection" contract as Thrifty."""

    def __init__(self, *, config: str, detection_config: str, template_bank: str,
                 module_root: str, output_dir: str) -> None:
        if module_root not in sys.path:
            sys.path.insert(0, module_root)
        import ganon_cli_local_white as glw
        from ganon_cli_detection_modes import run_detection_pipeline
        from ganon_cli_runtime import load_runtime_context
        from template_bank_io import load_template_bank

        # Reuse the CLI's OWN parser to get a fully-defaulted, valid args Namespace.
        # parse_args() enforces "exactly one source", so pass a PLACEHOLDER --wav —
        # it's never read: load_runtime_context's _resolve_runtime_source
        # short-circuits on `preloaded` before it looks at args.wav.
        argv = ["poe", "--wav", "/tmp/_poe_placeholder.wav",
                "--template-bank", template_bank, "--config", config,
                "--detection-config", detection_config, "--module-root", module_root,
                "--output-dir", output_dir]
        saved = sys.argv
        try:
            sys.argv = argv
            self._args = glw.parse_args()
        finally:
            sys.argv = saved

        # Warm: load configs + template bank once; reuse across every burst.
        self._cache = (glw.load_main_config(config), glw.load_json(detection_config),
                       load_template_bank(template_bank))
        self._load_runtime_context = load_runtime_context
        self._run_pipeline = run_detection_pipeline
        # load_runtime_context takes its helpers injected (all defined in the CLI).
        self._deps = dict(
            EPOCH=glw.EPOCH, RuntimeContext=glw.RuntimeContext,
            load_main_config=glw.load_main_config, load_json=glw.load_json,
            compute_time_roi_seconds=glw.compute_time_roi_seconds,
            probe_wav_directory_for_context=glw.probe_wav_directory_for_context,
            fetch_qst_audio_to_signal=glw.fetch_qst_audio_to_signal,
            fetch_iei_audio_to_signal=glw.fetch_iei_audio_to_signal,
            load_ndc_signal=glw.load_ndc_signal,
            parse_standard_wav_filename=glw.parse_standard_wav_filename,
        )
        # Self-report exactly WHAT loaded, so the running detector proves it's on the
        # optimized local_white engine + the new template bank (not the old
        # ganon_cli_v4 / old .npz that also ship in the package).
        import ganon_cli_detection_modes as _dm
        main_cfg, det_cfg, tbank = self._cache
        log.info("engine: run_detection_pipeline <- %s", _dm.__file__)
        log.info("template bank (%s): %s", template_bank,
                 {k: list(getattr(v, "shape", ())) for k, v in tbank.items()})
        log.info("config=%s detection_config=%s source=%s threshold_mode=%s",
                 os.path.basename(config), os.path.basename(detection_config),
                 det_cfg.get("detection_source"), det_cfg.get("threshold_mode"))

    def detect(self, preloaded):
        ctx, _timings = self._load_runtime_context(
            self._args, preloaded=preloaded, reuse_configs_templates=self._cache,
            **self._deps)
        return self._run_pipeline(ctx, self._args, {})


def _publish(r, stream: str, maxlen: int, eid: str, f: dict, cand, model_name: str) -> None:
    now_ms = int(time.time() * 1000)
    corr = float(getattr(cand, "correlation", 0.0) or 0.0)
    ptp = getattr(cand, "prob_tp", None)
    fields = {
        b"detection_id": f"{_s(f, b'device_id', '?')}:{eid}".encode(),
        b"device_id": _b(f, b"device_id", b"?"),
        b"origin": _b(f, b"origin", b"gov"),
        b"seq": _b(f, b"seq", b"0"),
        b"captured_ms": _b(f, b"captured_ms", str(now_ms).encode()),
        b"received_ms": _b(f, b"received_ms", str(now_ms).encode()),
        b"site": _b(f, b"site", b""),
        b"lat": _b(f, b"lat", b""),
        b"lon": _b(f, b"lon", b""),
        b"model_name": model_name.encode(),
        b"model_version": model_name.encode(),
        b"ae_drone_score": repr(corr).encode(),
        b"validator": b"poe-direct",
        # ganon_* keys carry the score for the detections-schema readers (admin/review).
        b"ganon_correlation": repr(corr).encode(),
        b"ganon_prob_tp": (b"" if ptp is None else repr(float(ptp)).encode()),
        b"ganon_min_freq": repr(float(getattr(cand, "min_freq", 0.0) or 0.0)).encode(),
        b"ganon_max_freq": repr(float(getattr(cand, "max_freq", 0.0) or 0.0)).encode(),
        b"ganon_start_seconds": repr(float(getattr(cand, "start_seconds", 0.0) or 0.0)).encode(),
        b"ganon_end_seconds": repr(float(getattr(cand, "end_seconds", 0.0) or 0.0)).encode(),
        b"ganon_platform": (getattr(cand, "platform", "") or "").encode(),
        b"ganon_detail": b"poe owa direct (local_white, no validator stage)",
        b"confirmed": b"1",
        b"confirmed_ms": str(now_ms).encode(),
    }
    r.xadd(stream, fields, maxlen=maxlen, approximate=True)


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    import redis  # runtime dep for the service only
    from flac_source import burst_fields_to_signal
    from poe.windower import Windower

    pkg = _env("POE_MODULE_ROOT", "/app/ganon_pkg")
    det = PoeDetector(
        config=_env("POE_CONFIG", f"{pkg}/GE_init_local_white_config.json"),
        detection_config=_env("POE_DETECTION_CONFIG", f"{pkg}/SINGLE_STAT_local_white.json"),
        template_bank=_env("POE_TEMPLATE_BANK", f"{pkg}/template.npz"),
        module_root=pkg,
        output_dir=_env("POE_OUTPUT_DIR", "/tmp/poe_out"),
    )
    model_name = _env("POE_MODEL_NAME", "poe")
    url = _env("REDIS_URL", "redis://localhost:6379/0")
    stream = _env("POE_STREAM", "audio_bursts_owa")
    group = _env("POE_GROUP", "poe")
    consumer = _env("POE_CONSUMER", socket.gethostname())
    det_stream = _env("DETECTIONS_STREAM", "detections")
    maxlen = int(_env("DETECTIONS_MAXLEN", "10000"))
    block_ms = int(_env("POE_BLOCK_MS", "5000"))

    window_mode = _env("POE_WINDOW_MODE", "window").strip().lower() != "burst"
    if window_mode:
        window_s = float(_env("POE_WINDOW_SECONDS", "150"))
        hop_s = float(_env("POE_HOP_SECONDS", "30"))
        min_window_s = float(_env("POE_MIN_WINDOW_SECONDS", str(window_s)))
        suppress_s = float(_env("POE_SUPPRESS_SECONDS", "0"))
        w = Windower(window_s=window_s, hop_s=hop_s, min_window_s=min_window_s,
                     suppress_s=suppress_s)
        log.info("poe WINDOW mode: window=%.0fs hop=%.0fs min=%.0fs suppress=%.0fs",
                 window_s, hop_s, min_window_s, suppress_s)
    else:
        w = None
        log.info("poe BURST mode (per-burst; detection min_duration will reject <20s)")

    r = redis.from_url(url)  # binary-safe for FLAC
    try:
        r.xgroup_create(stream, group, id="$", mkstream=True)
    except redis.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise
    log.info("poe warm up; stream=%s group=%s consumer=%s -> %s (model=%s)",
             stream, group, consumer, det_stream, model_name)

    while True:
        resp = r.xreadgroup(group, consumer, {stream: ">"}, count=8, block=block_ms)
        if not resp:
            if window_mode:
                w.evict_idle(time.time())
            continue
        _key, entries = resp[0]
        for entry_id, fields in entries:
            eid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
            dev = _s(fields, b"device_id")
            try:
                sig = burst_fields_to_signal(fields)  # (signal,fs,start,dur,sta,net,chan)
                if window_mode:
                    window = w.add(dev, sig)
                    if window is None:
                        continue  # buffered; hop not due yet (ack in finally)
                    span = float(window[3])
                    win_end = window[2].timestamp() + span
                    t0 = time.perf_counter()
                    cands = det.detect(window)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    if cands:
                        best = max(cands, key=lambda c: getattr(c, "correlation", 0.0) or 0.0)
                        if w.should_publish(dev, win_end):
                            _publish(r, det_stream, maxlen, eid, fields, best, model_name)
                            log.info("%s dev=%s DETECT corr=%.3f prob_tp=%s "
                                     "(%.0fms, window=%.0fs, %d cand)", eid, dev,
                                     float(best.correlation), best.prob_tp, dt_ms,
                                     span, len(cands))
                        else:
                            log.info("%s dev=%s detect-suppressed corr=%.3f "
                                     "(%.0fms, window=%.0fs)", eid, dev,
                                     float(best.correlation), dt_ms, span)
                    else:
                        log.info("%s dev=%s clear (%.0fms, window=%.0fs)",
                                 eid, dev, dt_ms, span)
                else:
                    t0 = time.perf_counter()
                    cands = det.detect(sig)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    if cands:
                        best = max(cands, key=lambda c: getattr(c, "correlation", 0.0) or 0.0)
                        _publish(r, det_stream, maxlen, eid, fields, best, model_name)
                        log.info("%s dev=%s DETECT corr=%.3f prob_tp=%s (%.0fms, %d cand)",
                                 eid, dev, float(best.correlation), best.prob_tp, dt_ms,
                                 len(cands))
                    else:
                        log.info("%s dev=%s clear (%.0fms)", eid, dev, dt_ms)
            except Exception as e:  # never let one bad burst kill the loop
                log.warning("%s ERROR: %s", eid, e)
            finally:
                r.xack(stream, group, entry_id)


if __name__ == "__main__":
    raise SystemExit(main())
