#!/usr/bin/env python3
"""Navi — warm streaming GANON detector for the OWA ring (replaces Thrifty).

Modeled on Phantom (validator/ganon_v4_pkg/service.py): load the GANON detector
ONCE (configs + template bank), then consume audio bursts from Redis and run
detection warm **in-process** — no subprocess, no reload. The drop's CLI was
batch-on-static-data; Navi keeps its template + settings but streams.

Unlike Phantom (which CONFIRMS quad cascade candidates), Navi runs on RAW OWA
bursts and DIRECT-publishes detections to the `detections` stream — no separate
validator stage — like Thrifty's DirectDetectionPublisher, but
`validator="navi-direct"` and the GANON `local_white` engine instead of YAMNet.

A ~5 s OWA burst can never satisfy the detection config's min_duration (20 s), so
detection runs on an overlapping rolling WINDOW per station (see navi.windower),
at full 8 kHz (no decimation → full bandwidth, no detection-quality risk). One
150 s window costs ~22 s of compute, so Navi SHARDS the station set across
replicas and (optionally) runs several windows concurrently per replica.

Sharding
--------
A Redis consumer group round-robins entries across consumers, which would split
one station's bursts across replicas and break its window. So each shard reads
the WHOLE stream on its OWN consumer group and only windows the stations that
hash into it: ``crc32(device) % NAVI_SHARD_COUNT == idx``. Out-of-shard bursts are
acked and skipped. NAVI_SHARD_COUNT=1 (default) = one consumer handles every station.

Each replica needs a DISTINCT idx. A single Container App gives all replicas the
same env, so idx is claimed from a Redis lease (SET NX on navi:shard:lease:<i>):
run ONE app with NAVI_SHARD_COUNT replicas and they self-assign 0..K-1, renewing
via a CAS heartbeat and exiting to re-claim if a lease is lost. Alternatively set
NAVI_SHARD_INDEX explicitly for a fixed K-separate-apps layout.

Environment
-----------
  REDIS_URL             redis (default redis://localhost:6379/0)
  NAVI_STREAM           input burst stream (default audio_bursts_owa)
  NAVI_GROUP            consumer group base (default navi; shard suffix -s<idx> when K>1)
  NAVI_CONSUMER         consumer name (default hostname)
  DETECTIONS_STREAM     output detections stream (default detections; point elsewhere to shadow)
  DETECTIONS_MAXLEN     stream trim (default 10000)
  NAVI_SHARD_COUNT      number of shards K = replica count (default 1)
  NAVI_SHARD_INDEX      fixed shard index (unset = claim via Redis lease)
  NAVI_LEASE_TTL_MS     shard-lease TTL, renewed every TTL/3 (default 30000)
  NAVI_CONCURRENCY      windows detected in parallel per replica (default 1 = inline)
  NAVI_CONFIG           GANON main config (default ganon_pkg/GE_init_local_white_config.json)
  NAVI_DETECTION_CONFIG detection config  (default ganon_pkg/SINGLE_STAT_local_white.json)
  NAVI_TEMPLATE_BANK    npz template bank (default ganon_pkg/template.npz)
  NAVI_MODULE_ROOT      ganon pkg dir (default /app/ganon_pkg)
  NAVI_MODEL_NAME       stamped on detections (default navi)
  NAVI_BLOCK_MS         XREAD block ms (default 5000)
  NAVI_WINDOW_MODE      window | burst  (default window)
  NAVI_WINDOW_SECONDS   rolling window length (default 150 = 2.5 min)
  NAVI_HOP_SECONDS      detect every N new audio-seconds (default 60)
  NAVI_MIN_WINDOW_SECONDS  don't detect until buffer spans this (default = window)
  NAVI_SUPPRESS_SECONDS don't re-publish same station within N s (default 0 = every hop)
  NAVI_STATS_SECONDS    period for the shard station-set / throughput log (default 120)

Requires redis-py. The audio field is binary FLAC, so decode_responses=False.
"""
from __future__ import annotations

import logging
import os
import socket
import sys
import threading
import time
import zlib

log = logging.getLogger("navi")


from navi.assembler import _reclaim   # same XPENDING->XCLAIM sweep the assembler uses


def _reclaim_cfg():
    """Shared reclaim knobs. Redis here is 6.0.14 — no XAUTOCLAIM — so orphaned
    PEL entries need the explicit sweep or they are stranded forever."""
    return (int(_env("NAVI_RECLAIM_IDLE_MS", "300000")),
            float(_env("NAVI_RECLAIM_INTERVAL_S", "300")))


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


def shard_of(device: str, k: int) -> int:
    """Stable station->shard: crc32 mod K. Fallback only — crc32 clumps a small,
    fixed station set unevenly (32 OWA stations -> one shard got 8, another 0), so
    the loop uses ShardAssigner instead. Same device always lands in one shard."""
    return zlib.crc32(device.encode()) % k if k > 1 else 0


# Atomic balanced assign: first replica to see a station round-robins it to the next
# shard (INCR counter % K) and records it; everyone else reads that record. HSETNX +
# give-back keeps it race-free, so K shards each get 32/K +-1 stations (not crc32's clump).
_ASSIGN_LUA = """
local cur = redis.call('hget', KEYS[1], ARGV[1])
if cur then return cur end
local n = redis.call('incr', KEYS[2])
local shard = tostring((n - 1) % tonumber(ARGV[2]))
if redis.call('hsetnx', KEYS[1], ARGV[1], shard) == 1 then
  return shard
end
redis.call('decr', KEYS[2])
return redis.call('hget', KEYS[1], ARGV[1])
"""


class ShardAssigner:
    """Balanced, stable station->shard assignment shared across replicas via Redis.
    Keyed by K so changing the shard count starts a fresh, balanced map."""

    def __init__(self, r, k: int) -> None:
        self.r = r
        self.k = k
        self.assign_key = f"navi:assign:k{k}"
        self.seq_key = f"navi:assign:seq:k{k}"
        self._script = r.register_script(_ASSIGN_LUA)
        self._cache: dict[str, int] = {}

    def shard(self, device: str) -> int:
        s = self._cache.get(device)
        if s is not None:
            return s
        try:
            v = self._script(keys=[self.assign_key, self.seq_key], args=[device, self.k])
            s = int(v)
        except Exception:  # redis blip: deterministic fallback, cache-free so it retries
            return shard_of(device, self.k)
        self._cache[device] = s
        return s


_LEASE_KEY = "navi:shard:lease:{}"
# Lua CAS: renew (PEXPIRE) only if the lease still holds OUR value; return 1 kept, 0 lost.
_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('pexpire', KEYS[1], ARGV[2])
else
  return 0
end
"""


def claim_shard(r, k: int, consumer: str, ttl_ms: int) -> int:
    """Claim the lowest free shard index [0,K) via SET NX. With exactly K replicas
    each grabs a distinct index; a surplus replica blocks here until one frees.
    Returns the claimed index (its bursts are the stations hashing to it)."""
    import time as _t
    attempt = 0
    while True:
        for i in range(k):
            if r.set(_LEASE_KEY.format(i), consumer, nx=True, px=ttl_ms):
                return i
        attempt += 1
        if attempt % 6 == 1:
            log.info("navi waiting for a free shard lease (0..%d all held)...", k - 1)
        _t.sleep(ttl_ms / 3000.0)


def start_lease_heartbeat(r, idx: int, consumer: str, ttl_ms: int) -> None:
    """Renew our shard lease in the background; if we ever LOSE it (missed renewals →
    another replica took the shard), exit so Container Apps restarts us and we re-claim
    cleanly — safer than switching shards (and thus consumer group + buffers) mid-life."""
    key = _LEASE_KEY.format(idx)
    interval = ttl_ms / 3000.0
    renew = r.register_script(_RENEW_LUA)

    def _beat():
        import time as _t
        while True:
            _t.sleep(interval)
            try:
                if not renew(keys=[key], args=[consumer, ttl_ms]):
                    log.error("navi LOST shard-%d lease — exiting to re-claim", idx)
                    os._exit(1)
            except Exception as e:  # transient redis blip: keep trying until TTL lapses
                log.warning("navi lease renew error (shard %d): %s", idx, e)

    threading.Thread(target=_beat, name="navi-lease", daemon=True).start()


class NaviDetector:
    """Warm local_white GANON: load configs + template bank ONCE, then
    ``detect(preloaded)`` per window (preloaded = the 7-tuple from
    ``flac_source.burst_fields_to_signal``). Returns the pipeline's
    ``list[SummaryCandidate]`` — non-empty == a detection (thresholds already
    applied), same "the gate decision IS the detection" contract as Thrifty.

    ``detect`` is safe to call from multiple threads: the pipeline forks a
    per-call worker process (max_workers=1), so concurrent calls run on separate
    cores; the shared config/template cache is read-only during a run."""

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
        # --max-workers 1: each detect() forks ONE worker, so N concurrent detect()
        # calls use N cores (not N*allcores) — keeps NAVI_CONCURRENCY predictable.
        argv = ["navi", "--wav", "/tmp/_navi_placeholder.wav",
                "--template-bank", template_bank, "--config", config,
                "--detection-config", detection_config, "--module-root", module_root,
                "--output-dir", output_dir, "--max-workers", "1"]
        saved = sys.argv
        try:
            sys.argv = argv
            self._args = glw.parse_args()
        finally:
            sys.argv = saved

        # Warm: load configs + template bank once; reuse across every window.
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
        # optimized local_white engine + the new template bank.
        import ganon_cli_detection_modes as _dm
        main_cfg, det_cfg, tbank = self._cache
        log.info("engine: run_detection_pipeline <- %s", _dm.__file__)
        log.info("template bank (%s): %s", template_bank,
                 {k: list(getattr(v, "shape", ())) for k, v in tbank.items()})
        log.info("config=%s detection_config=%s source=%s threshold_mode=%s decimation=%s",
                 os.path.basename(config), os.path.basename(detection_config),
                 det_cfg.get("detection_source"), det_cfg.get("threshold_mode"),
                 main_cfg.get("spectrogram", {}).get("default_decimation"))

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
        b"validator": b"navi-direct",
        # ganon_* keys carry the score for the detections-schema readers (admin/review).
        b"ganon_correlation": repr(corr).encode(),
        b"ganon_prob_tp": (b"" if ptp is None else repr(float(ptp)).encode()),
        b"ganon_min_freq": repr(float(getattr(cand, "min_freq", 0.0) or 0.0)).encode(),
        b"ganon_max_freq": repr(float(getattr(cand, "max_freq", 0.0) or 0.0)).encode(),
        b"ganon_start_seconds": repr(float(getattr(cand, "start_seconds", 0.0) or 0.0)).encode(),
        b"ganon_end_seconds": repr(float(getattr(cand, "end_seconds", 0.0) or 0.0)).encode(),
        b"ganon_platform": (getattr(cand, "platform", "") or "").encode(),
        b"ganon_detail": b"navi owa direct (local_white, no validator stage)",
        b"confirmed": b"1",
        b"confirmed_ms": str(now_ms).encode(),
    }
    r.xadd(stream, fields, maxlen=maxlen, approximate=True)


class _Stats:
    """Rolling shard telemetry: which stations this shard owns + detect throughput."""
    def __init__(self) -> None:
        self.stations: set[str] = set()
        self.windows = 0
        self.detect_ms_sum = 0.0
        self.lock = threading.Lock()

    def saw(self, dev: str) -> None:
        self.stations.add(dev)

    def window(self, dt_ms: float) -> None:
        with self.lock:
            self.windows += 1
            self.detect_ms_sum += dt_ms


def _build_detector():
    pkg = _env("NAVI_MODULE_ROOT", "/app/ganon_pkg")
    return NaviDetector(
        config=_env("NAVI_CONFIG", f"{pkg}/GE_init_local_white_config.json"),
        detection_config=_env("NAVI_DETECTION_CONFIG", f"{pkg}/SINGLE_STAT_local_white.json"),
        template_bank=_env("NAVI_TEMPLATE_BANK", f"{pkg}/template.npz"),
        module_root=pkg,
        output_dir=_env("NAVI_OUTPUT_DIR", "/tmp/navi_out"),
    ), _env("NAVI_MODEL_NAME", "navi")


def _run_windows_mode() -> int:
    """Stateless detector: consume pre-assembled 150s windows (from navi.assembler)
    off `navi_windows` via a PLAIN consumer group — Redis round-robins whole windows
    across replicas, so load is inherently balanced and scaling = adding replicas.
    No windower/shard/lease/assigner: each message already IS a complete window."""
    import redis
    from concurrent.futures import ThreadPoolExecutor
    from flac_source import burst_fields_to_signal

    det, model_name = _build_detector()
    url = _env("REDIS_URL", "redis://localhost:6379/0")
    stream = _env("NAVI_WINDOWS_STREAM", "navi_windows")
    group = _env("NAVI_GROUP", "navi")
    consumer = _env("NAVI_CONSUMER", socket.gethostname())
    det_stream = _env("DETECTIONS_STREAM", "detections")
    maxlen = int(_env("DETECTIONS_MAXLEN", "10000"))
    block_ms = int(_env("NAVI_BLOCK_MS", "5000"))
    concurrency = max(1, int(_env("NAVI_CONCURRENCY", "1")))
    stats_s = float(_env("NAVI_STATS_SECONDS", "120"))
    suppress_s = float(_env("NAVI_SUPPRESS_SECONDS", "0"))

    r = redis.from_url(url)
    pool = ThreadPoolExecutor(max_workers=concurrency) if concurrency > 1 else None
    inflight = threading.Semaphore(concurrency)
    stats = _Stats()

    def should_publish(dev: str) -> bool:
        # Overlapping windows re-see a persistent event; suppress_s>0 de-dups a
        # station GLOBALLY across replicas via a short Redis NX key. Default 0 = every window.
        if suppress_s <= 0:
            return True
        try:
            return bool(r.set(f"navi:pub:{dev}", b"1", nx=True, ex=int(suppress_s)))
        except Exception:
            return True

    def run_detect(sig, eid, fields, dev):
        try:
            span = float(sig[3])
            t0 = time.perf_counter()
            cands = det.detect(sig)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            stats.window(dt_ms)
            if cands:
                best = max(cands, key=lambda c: getattr(c, "correlation", 0.0) or 0.0)
                if should_publish(dev):
                    _publish(r, det_stream, maxlen, eid, fields, best, model_name)
                    log.info("%s dev=%s DETECT corr=%.3f prob_tp=%s (%.0fms, window=%.0fs, %d cand)",
                             eid, dev, float(best.correlation), best.prob_tp, dt_ms, span, len(cands))
                else:
                    log.info("%s dev=%s detect-suppressed corr=%.3f (%.0fms, window=%.0fs)",
                             eid, dev, float(best.correlation), dt_ms, span)
            else:
                log.info("%s dev=%s clear (%.0fms, window=%.0fs)", eid, dev, dt_ms, span)
        except Exception as e:
            log.warning("%s dev=%s detect ERROR: %s", eid, dev, e)
        finally:
            if pool is not None:
                inflight.release()

    try:
        r.xgroup_create(stream, group, id="$", mkstream=True)
    except redis.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise
    log.info("navi WINDOWS source; %s (group=%s) consumer=%s concurrency=%d -> %s (model=%s)",
             stream, group, consumer, concurrency, det_stream, model_name)

    last_stats = time.time()
    reclaim_idle_ms, reclaim_every_s = _reclaim_cfg()
    last_reclaim = 0.0          # 0.0 -> sweep on the first pass, like the detector
    while True:
        resp = r.xreadgroup(group, consumer, {stream: ">"}, count=2, block=block_ms)
        now = time.time()
        if now - last_stats >= stats_s:
            with stats.lock:
                avg = (stats.detect_ms_sum / stats.windows) if stats.windows else 0.0
                nwin = stats.windows
            log.info("navi windows_done=%d avg_detect=%.0fms stations=%d :: %s",
                     nwin, avg, len(stats.stations), " ".join(sorted(stats.stations)))
            last_stats = now
        # Take back windows orphaned by a replica that died mid-detect. XCLAIM's
        # min-idle protects a peer's in-flight work (this app runs 3 replicas).
        entries = list(resp[0][1]) if resp else []
        if reclaim_every_s > 0 and now - last_reclaim >= reclaim_every_s:
            last_reclaim = now
            entries = _reclaim(r, stream, group, consumer, reclaim_idle_ms) + entries
        if not entries:
            continue
        for entry_id, fields in entries:
            eid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
            dev = _s(fields, b"device_id")
            try:
                stats.saw(dev)
                sig = burst_fields_to_signal(fields)  # each message already IS a window
                if pool is not None:
                    inflight.acquire()   # backpressure: stop reading when C detects in flight
                    pool.submit(run_detect, sig, eid, fields, dev)
                else:
                    run_detect(sig, eid, fields, dev)
            except Exception as e:
                log.warning("%s ERROR: %s", eid, e)
            finally:
                r.xack(stream, group, entry_id)


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Both roles ship in one image and run the default entrypoint (python -m
    # navi.service); NAVI_ROLE selects which — avoids fragile --command overrides.
    if _env("NAVI_ROLE", "detector").strip().lower() == "assembler":
        from navi.assembler import main as assembler_main
        return assembler_main()
    source = _env("NAVI_SOURCE", "windows").strip().lower()
    if source == "windows":
        return _run_windows_mode()
    return _run_bursts_mode()


def _run_bursts_mode() -> int:
    """Legacy self-sharding path: consume raw bursts, window + shard/lease/assign
    in-detector. Superseded by NAVI_SOURCE=windows + navi.assembler; kept as fallback."""
    import redis  # runtime dep for the service only
    from flac_source import burst_fields_to_signal
    from navi.windower import Windower

    pkg = _env("NAVI_MODULE_ROOT", "/app/ganon_pkg")
    det = NaviDetector(
        config=_env("NAVI_CONFIG", f"{pkg}/GE_init_local_white_config.json"),
        detection_config=_env("NAVI_DETECTION_CONFIG", f"{pkg}/SINGLE_STAT_local_white.json"),
        template_bank=_env("NAVI_TEMPLATE_BANK", f"{pkg}/template.npz"),
        module_root=pkg,
        output_dir=_env("NAVI_OUTPUT_DIR", "/tmp/navi_out"),
    )
    model_name = _env("NAVI_MODEL_NAME", "navi")
    url = _env("REDIS_URL", "redis://localhost:6379/0")
    stream = _env("NAVI_STREAM", "audio_bursts_owa")
    base_group = _env("NAVI_GROUP", "navi")
    consumer = _env("NAVI_CONSUMER", socket.gethostname())
    det_stream = _env("DETECTIONS_STREAM", "detections")
    maxlen = int(_env("DETECTIONS_MAXLEN", "10000"))
    block_ms = int(_env("NAVI_BLOCK_MS", "5000"))
    k = max(1, int(_env("NAVI_SHARD_COUNT", "1")))
    shard_index_env = _env("NAVI_SHARD_INDEX")  # set = fixed (K-app deploy); unset = lease
    lease_ttl_ms = int(_env("NAVI_LEASE_TTL_MS", "30000"))
    concurrency = max(1, int(_env("NAVI_CONCURRENCY", "1")))
    stats_s = float(_env("NAVI_STATS_SECONDS", "120"))

    window_mode = _env("NAVI_WINDOW_MODE", "window").strip().lower() != "burst"
    if window_mode:
        window_s = float(_env("NAVI_WINDOW_SECONDS", "150"))
        hop_s = float(_env("NAVI_HOP_SECONDS", "60"))
        min_window_s = float(_env("NAVI_MIN_WINDOW_SECONDS", str(window_s)))
        suppress_s = float(_env("NAVI_SUPPRESS_SECONDS", "0"))
        w = Windower(window_s=window_s, hop_s=hop_s, min_window_s=min_window_s,
                     suppress_s=suppress_s)
        log.info("navi WINDOW mode: window=%.0fs hop=%.0fs min=%.0fs suppress=%.0fs",
                 window_s, hop_s, min_window_s, suppress_s)
    else:
        w = None
        log.info("navi BURST mode (per-burst; detection min_duration will reject <20s)")

    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=concurrency) if concurrency > 1 else None
    inflight = threading.Semaphore(concurrency)   # bound windows-in-flight = backpressure
    wlock = threading.Lock()                       # guards windower across worker threads
    stats = _Stats()

    r = redis.from_url(url)  # binary-safe for FLAC

    # Resolve this replica's shard: K=1 -> everything; fixed index via env (K separate
    # apps); else claim a lease so K replicas of ONE app each self-assign a shard.
    if k == 1:
        idx = 0
    elif shard_index_env is not None:
        idx = min(max(0, int(shard_index_env)), k - 1)
    else:
        idx = claim_shard(r, k, consumer, lease_ttl_ms)
        start_lease_heartbeat(r, idx, consumer, lease_ttl_ms)
        log.info("navi claimed shard %d/%d (lease)", idx, k)
    # Each shard reads the whole stream on its own group so nothing round-robins a
    # station's bursts away from it.
    group = base_group if k == 1 else f"{base_group}-s{idx}"

    assigner = ShardAssigner(r, k) if k > 1 else None

    try:
        r.xgroup_create(stream, group, id="$", mkstream=True)
    except redis.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise
    log.info("navi warm up; stream=%s group=%s consumer=%s shard=%d/%d concurrency=%d -> %s (model=%s)",
             stream, group, consumer, idx, k, concurrency, det_stream, model_name)

    def process_window(window, eid, fields, dev):
        """Detect on one window + publish/log. Runs inline (concurrency=1) or in a
        worker thread. Only windower mutation (should_publish) is locked."""
        try:
            span = float(window[3])
            win_end = window[2].timestamp() + span
            t0 = time.perf_counter()
            cands = det.detect(window)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            stats.window(dt_ms)
            if cands:
                best = max(cands, key=lambda c: getattr(c, "correlation", 0.0) or 0.0)
                with wlock:
                    pub = w.should_publish(dev, win_end)
                if pub:
                    _publish(r, det_stream, maxlen, eid, fields, best, model_name)
                    log.info("%s dev=%s DETECT corr=%.3f prob_tp=%s (%.0fms, window=%.0fs, %d cand)",
                             eid, dev, float(best.correlation), best.prob_tp, dt_ms, span, len(cands))
                else:
                    log.info("%s dev=%s detect-suppressed corr=%.3f (%.0fms, window=%.0fs)",
                             eid, dev, float(best.correlation), dt_ms, span)
            else:
                log.info("%s dev=%s clear (%.0fms, window=%.0fs)", eid, dev, dt_ms, span)
        except Exception as e:
            log.warning("%s dev=%s detect ERROR: %s", eid, dev, e)
        finally:
            if pool is not None:
                inflight.release()

    last_stats = time.time()
    reclaim_idle_ms, reclaim_every_s = _reclaim_cfg()
    last_reclaim = 0.0
    while True:
        resp = r.xreadgroup(group, consumer, {stream: ">"}, count=8, block=block_ms)
        now = time.time()
        if now - last_stats >= stats_s:
            with stats.lock:
                avg = (stats.detect_ms_sum / stats.windows) if stats.windows else 0.0
                nwin = stats.windows
            log.info("navi shard=%d/%d stations=%d windows=%d avg_detect=%.0fms :: %s",
                     idx, k, len(stats.stations), nwin, avg,
                     " ".join(sorted(stats.stations)))
            last_stats = now
        entries = list(resp[0][1]) if resp else []
        if reclaim_every_s > 0 and now - last_reclaim >= reclaim_every_s:
            last_reclaim = now
            entries = _reclaim(r, stream, group, consumer, reclaim_idle_ms) + entries
        if not entries:
            if window_mode:
                with wlock:
                    w.evict_idle(now)
            continue
        for entry_id, fields in entries:
            eid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
            dev = _s(fields, b"device_id")
            try:
                if assigner is not None and assigner.shard(dev) != idx:
                    continue  # not our shard — ack & skip (finally)
                stats.saw(dev)
                sig = burst_fields_to_signal(fields)  # (signal,fs,start,dur,sta,net,chan)
                if window_mode:
                    with wlock:
                        window = w.add(dev, sig)
                    if window is None:
                        continue  # buffered; hop not due yet (ack in finally)
                    if pool is not None:
                        inflight.acquire()  # blocks (stops reading) when C detects in flight
                        pool.submit(process_window, window, eid, fields, dev)
                    else:
                        process_window(window, eid, fields, dev)
                else:
                    t0 = time.perf_counter()
                    cands = det.detect(sig)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    stats.window(dt_ms)
                    if cands:
                        best = max(cands, key=lambda c: getattr(c, "correlation", 0.0) or 0.0)
                        _publish(r, det_stream, maxlen, eid, fields, best, model_name)
                        log.info("%s dev=%s DETECT corr=%.3f prob_tp=%s (%.0fms, %d cand)",
                                 eid, dev, float(best.correlation), best.prob_tp, dt_ms, len(cands))
                    else:
                        log.info("%s dev=%s clear (%.0fms)", eid, dev, dt_ms)
            except Exception as e:  # never let one bad burst kill the loop
                log.warning("%s ERROR: %s", eid, e)
            finally:
                r.xack(stream, group, entry_id)


if __name__ == "__main__":
    raise SystemExit(main())
