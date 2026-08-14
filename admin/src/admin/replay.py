"""On-demand GANON replay — "call the model directly" from the dashboard.

Runs the staged ``ganon_replay.py`` (from the ganon-v4 pkg) as a background
subprocess for a chosen device + window: it locates that device's hourly FLAC
blobs via the ``audio_catalog`` Cosmos index, pulls them from blob, decodes to
8 kHz, runs the warm GanonDetector, and writes ``decisions.jsonl`` (one row per
GANON fire). We track jobs in-memory and surface the decisions to the Replay tab.

Auth: catalog via the admin's managed identity (DefaultAzureCredential +
AZURE_CLIENT_ID); blob via BLOB_CONNECTION_STRING (shared-key, wired from the
storage account in TF — no key handled in app code). Scope guard: Hot/Cool only
in practice (recent windows), duration capped, so a run can't trigger a big
Archive rehydrate.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field

log = logging.getLogger("admin.replay")

# Detection config + template bank per selectable backend (lives in the pkg).
# "Phantom" (key `randomforest`) is the PRODUCTION validator config — GANON v6p
# science with the RF TP/FP gate (the deployed gate; the HGB cascade is
# unvalidated). It's the dropdown default. The v6 cascade is offered second and
# flagged: it runs heavier (slower + more memory over a whole hour).
# NOTE: the keys stay `randomforest`/`cascade` for ganon_replay.py compat; only
# the operator-facing labels carry the model names.
BACKENDS = {
    "randomforest": {
        "label": "Phantom — GANON v6p (production · RF gate)",
        "detection_config": "drone_8.2WAV.json",
        "template_bank": "templates_drones_2temps.npz",
    },
    "cascade": {
        "label": "GANON v6 cascade (heavier · unvalidated gate)",
        "detection_config": "cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json",
        "template_bank": "templates_shaw_drones_2temps.npz",
    },
    # Navi is NOT a config of the v4 engine — it is GANON's `local_white` engine,
    # which ships in its own package (ganon_v4_pkg has no ganon_cli_local_white.py).
    # `pkg` switches the whole package root for the subprocess. Configs mirror what
    # the live detector-owa actually runs: navi/src/navi/service.py defaults
    # NAVI_CONFIG / NAVI_DETECTION_CONFIG / NAVI_TEMPLATE_BANK to exactly these, and
    # the deployed app overrides none of them.
    "navi": {
        "label": "Navi — OWA local_white (production OWA detector)",
        "pkg": "navi",
        "main_config": "GE_init_local_white_config.json",
        "detection_config": "SINGLE_STAT_local_white.json",
        "template_bank": "template.npz",
    },
}


def hour_span(start_utc: str, end_utc: str) -> tuple[str, float, str, str]:
    """A requested time range -> the WHOLE-HOUR window the replay script can
    actually scan, plus the true range to filter results back to.

    ``ganon_replay.py`` selects blobs with ``lo_h <= hour_key < hi_h`` where both
    bounds are truncated to ``YYYYMMDDHH``. Any range inside a single hour makes
    ``lo_h == hi_h`` and selects NOTHING — which is why the tab was hour-only in
    practice even though it already offered a 0.25 h step. So: floor the start and
    ceil the end to hour boundaries for the subprocess, then drop detections that
    fall outside what was actually asked for.

    Returns ``(scan_start_iso, scan_hours, true_start_iso, true_end_iso)``.
    """
    import datetime as _dt

    def _parse(s: str) -> _dt.datetime:
        s = (s or "").strip().replace("Z", "+00:00")
        d = _dt.datetime.fromisoformat(s)
        return d.replace(tzinfo=_dt.timezone.utc) if d.tzinfo is None else d.astimezone(
            _dt.timezone.utc)

    s = _parse(start_utc)
    e = _parse(end_utc)
    if e <= s:
        raise ValueError("end must be after start")
    floor = s.replace(minute=0, second=0, microsecond=0)
    ceil = e.replace(minute=0, second=0, microsecond=0)
    if ceil < e:
        ceil += _dt.timedelta(hours=1)
    hours = (ceil - floor).total_seconds() / 3600.0
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return floor.strftime(fmt), hours, s.strftime(fmt), e.strftime(fmt)


@dataclass
class Job:
    id: str
    device: str
    start_utc: str
    hours: float
    backend: str
    status: str = "running"           # running | done | error
    started_ms: int = 0
    finished_ms: int = 0
    decisions: list = field(default_factory=list)
    blobs: int = 0
    fires: int = 0
    proc_s: float = 0.0          # GANON-reported compute seconds
    error: str = ""
    log_tail: list = field(default_factory=list)
    end_utc: str = ""             # true range end; scan window is hour-aligned around it
    scanned_hours: float = 0.0    # whole hours actually fed to GANON (>= requested span)
    trimmed: int = 0              # fires inside the scanned hours but outside the request
    images: list = field(default_factory=list)   # spectrogram PNG filenames kept for this job
    images_dropped: int = 0                     # over the per-job cap
    stage1: float | None = None   # tp_model stage-1 threshold override (None = backend config)
    stage2: float | None = None   # tp_model stage-2 threshold override
    corr: float | None = None     # high/low correlation threshold override

    def metrics(self) -> dict:
        """Speed/throughput metrics for backend comparison."""
        wall_s = (self.finished_ms - self.started_ms) / 1000.0 if self.finished_ms else None
        audio_s = self.blobs * 3600 if self.blobs else None  # ~1 h per hourly blob
        m = {
            "wall_s": round(wall_s, 1) if wall_s is not None else None,
            "compute_s": round(self.proc_s, 1) if self.proc_s else None,
            "audio_s": audio_s,
            "fires_per_audio_hr": round(self.fires / (audio_s / 3600), 2) if audio_s else None,
        }
        if self.proc_s and audio_s:
            m["x_realtime"] = round(audio_s / self.proc_s, 1)          # higher = faster
            m["compute_s_per_audio_min"] = round(self.proc_s / (audio_s / 60.0), 2)
        return m

    def public(self) -> dict:
        return {
            "id": self.id, "device": self.device, "start_utc": self.start_utc,
            "end_utc": self.end_utc, "scanned_hours": self.scanned_hours,
            "trimmed": self.trimmed,
            "hours": self.hours, "backend": self.backend, "status": self.status,
            "started_ms": self.started_ms, "finished_ms": self.finished_ms,
            "decisions": self.decisions, "blobs": self.blobs, "fires": self.fires,
            "error": self.error, "log_tail": self.log_tail[-12:],
            "images": self.images, "images_dropped": self.images_dropped,
            "stage1": self.stage1, "stage2": self.stage2, "corr": self.corr,
            "metrics": self.metrics(),
        }


def _within(decisions: list, start_iso: str, end_iso: str) -> tuple[list, int]:
    """Keep only fires inside the REQUESTED range, and say how many were dropped.

    GANON is fed whole hours, so a 02:23-02:47 request scans all of 02:00-03:00.
    Reporting those extra fires would answer a question the operator did not ask;
    silently dropping them without a count would hide that the scan was wider.
    A fire with no parseable timestamp is KEPT — losing a real detection to a
    formatting quirk is the worse error.
    """
    if not end_iso:
        return decisions, 0
    import datetime as _dt

    def _t(v):
        try:
            return _dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None

    lo, hi = _t(start_iso), _t(end_iso)
    if lo is None or hi is None:
        return decisions, 0
    kept, dropped = [], 0
    for d in decisions:
        ts = _t(d.get("detection_utc"))
        if ts is None or lo <= ts <= hi:
            kept.append(d)
        else:
            dropped += 1
    return kept, dropped


# GANON's local_white engine (Navi) renders a spectrogram PNG beside every summary
# JSON it writes — unconditionally, no config flag. Those land in the job's --out
# dir, which is deleted the moment the run finishes, so they were being produced
# and thrown away. Keep them under a stable base so a route can serve them, and
# delete them with the job.
PNG_BASE = os.path.join(tempfile.gettempdir(), "admin-replay-png")
MAX_IMAGES = 60          # bounds disk: a busy hour can fire a lot; ~1 MB each at 150 dpi


def _keep_images(job: "Job", out: str) -> None:
    """Move the run's PNGs out of the doomed temp dir, before it is removed."""
    try:
        names = sorted(n for n in os.listdir(out) if n.lower().endswith(".png"))
    except OSError:
        return
    if not names:
        return
    dest = os.path.join(PNG_BASE, job.id)
    try:
        os.makedirs(dest, exist_ok=True)
        for n in names[:MAX_IMAGES]:
            shutil.move(os.path.join(out, n), os.path.join(dest, n))
        job.images = names[:MAX_IMAGES]
        # Say what was dropped rather than silently showing a partial gallery.
        job.images_dropped = max(0, len(names) - MAX_IMAGES)
    except OSError as e:
        log.warning("replay job %s: keeping PNGs failed: %s", job.id, e)


def _drop_images(job_id: str) -> None:
    shutil.rmtree(os.path.join(PNG_BASE, job_id), ignore_errors=True)


class ReplayRunner:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._jobs: dict[str, Job] = {}
        self._catalog = None  # lazy cosmos client for the device dropdown
        self._sema = asyncio.Semaphore(getattr(cfg, "replay_max_concurrent", 2))

    @property
    def enabled(self) -> bool:
        return bool(self._cfg.replay_enabled) and os.path.isdir(self._cfg.replay_pkg_root)

    def pkg_root(self, backend: str) -> str:
        """Package root for a backend. Navi runs a different GANON ENGINE, not a
        different config, so it needs its own tree on PYTHONPATH and its own cwd."""
        if BACKENDS.get(backend, {}).get("pkg") == "navi" and self._cfg.replay_navi_pkg_root:
            return self._cfg.replay_navi_pkg_root
        return self._cfg.replay_pkg_root

    def available_backends(self) -> dict:
        """Only backends whose package is actually present in this image — a Navi
        option that 404s at run time is worse than no Navi option."""
        return {k: v for k, v in BACKENDS.items() if os.path.isdir(self.pkg_root(k))}

    # ---- device dropdown (from the audio catalog) -------------------------
    async def list_devices(self) -> list[dict]:
        """Distinct devices that have archived audio, with their site (for RBAC
        filtering upstream). Best-effort — empty list if the catalog is unreachable."""
        from .site import normalize_site
        try:
            cont = self._catalog_container()
            seen: dict[str, dict] = {}
            q = ("SELECT c.device_id, c.site, c.origin FROM c")
            async for r in cont.query_items(query=q):
                dev = r.get("device_id")
                if dev and dev not in seen:
                    seen[dev] = {
                        "device_id": dev,
                        "site": normalize_site(r.get("site"), dev, r.get("origin")),
                        "origin": r.get("origin", ""),
                    }
            return sorted(seen.values(), key=lambda d: d["device_id"])
        except Exception as e:  # pragma: no cover
            log.warning("replay device list failed: %s", e)
            return []

    def _catalog_container(self):
        if self._catalog is None:
            from azure.cosmos.aio import CosmosClient
            from azure.identity.aio import DefaultAzureCredential
            self._cred = DefaultAzureCredential()
            self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._cred)
            db = self._client.get_database_client(self._cfg.cosmos_database)
            self._catalog = db.get_container_client(self._cfg.replay_catalog_container)
        return self._catalog

    # ---- jobs -------------------------------------------------------------
    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    async def start(self, device: str, start_utc: str, hours: float, backend: str,
                    stage1: float | None = None, stage2: float | None = None,
                    corr: float | None = None, end_utc: str = "") -> Job:
        if backend not in BACKENDS:
            backend = "cascade"
        # A time RANGE is the real input now; `hours` stays for callers that still
        # pass a duration. Either way GANON is fed whole hours, because its window
        # filter cannot express anything finer — see `hour_span`.
        true_start, true_end = start_utc, end_utc
        if end_utc:
            scan_start, scan_hours, true_start, true_end = hour_span(start_utc, end_utc)
        else:
            scan_start, scan_hours, true_start, true_end = start_utc, float(hours), start_utc, ""
        scan_hours = max(0.0, min(scan_hours, self._cfg.replay_max_hours))
        job = Job(id=uuid.uuid4().hex[:12], device=device, start_utc=true_start,
                  hours=scan_hours, backend=backend, started_ms=int(time.time() * 1000),
                  stage1=stage1, stage2=stage2, corr=corr,
                  end_utc=true_end, scanned_hours=scan_hours)
        job._scan_start = scan_start
        self._jobs[job.id] = job
        self._prune()
        asyncio.create_task(self._run(job))
        return job

    def _prune(self) -> None:
        # keep the most recent ~25 jobs — and their images die with them, or the
        # temp dir grows without bound across restarts
        if len(self._jobs) > 25:
            for k in sorted(self._jobs, key=lambda j: self._jobs[j].started_ms)[:-25]:
                self._jobs.pop(k, None)
                _drop_images(k)

    def _env_for(self, backend: str) -> dict:
        b = BACKENDS[backend]
        root = self.pkg_root(backend)
        env = dict(os.environ)
        env.update({
            "CATALOG_COSMOS_ENDPOINT": self._cfg.cosmos_endpoint,
            "CATALOG_COSMOS_DATABASE": self._cfg.cosmos_database,
            "CATALOG_COSMOS_CONTAINER": self._cfg.replay_catalog_container,
            "BLOB_CONTAINER": self._cfg.replay_blob_container,
            "GANON_DETECTION_CONFIG": b["detection_config"],
            "GANON_TEMPLATE_BANK": b["template_bank"],
            "GANON_CONFIG": b.get("main_config") or self._cfg.replay_ganon_config,
            "GANON_MODULE_ROOT": root,
            "PYTHONPATH": root + os.pathsep + env.get("PYTHONPATH", ""),
            # Unbuffered so the subprocess's print() output streams to the tab
            # line-by-line (Python block-buffers stdout when it's a pipe).
            "PYTHONUNBUFFERED": "1",
        })
        if self._cfg.replay_blob_account_url:
            env["BLOB_ACCOUNT_URL"] = self._cfg.replay_blob_account_url
        if self._cfg.replay_blob_connection_string:
            env["BLOB_CONNECTION_STRING"] = self._cfg.replay_blob_connection_string
        return env

    def _apply_overrides(self, job: "Job", out: str, env: dict) -> None:
        """If the operator set stage1/stage2/corr, generate a per-job detection config
        (the selected backend's config + those threshold overrides) in the job's temp
        dir and point GANON at it. Keeps GANON code untouched — just a generated JSON."""
        if job.stage1 is None and job.stage2 is None and job.corr is None:
            return
        base = os.path.join(self.pkg_root(job.backend), BACKENDS[job.backend]["detection_config"])
        try:
            with open(base) as f:
                dc = json.load(f)
            if job.stage1 is not None:
                dc["tp_model_stage1_threshold"] = job.stage1
            if job.stage2 is not None:
                dc["tp_model_stage2_threshold"] = job.stage2
            if job.corr is not None:
                dc["high_threshold"] = dc["low_threshold"] = job.corr
            cfgpath = os.path.join(out, "override_detection_config.json")
            with open(cfgpath, "w") as f:
                json.dump(dc, f)
            env["GANON_DETECTION_CONFIG"] = cfgpath   # abs path; GANON _abs() passes it through
        except Exception as e:  # noqa: BLE001
            log.warning("replay job %s: override config failed: %s", job.id, e)

    async def _run(self, job: Job) -> None:
        async with self._sema:
            out = tempfile.mkdtemp(prefix=f"replay-{job.id}-")
            root = self.pkg_root(job.backend)
            script = os.path.join(root, "ganon_replay.py")
            cmd = [self._cfg.replay_python, script,
                   "--device", job.device,
                   "--start", getattr(job, "_scan_start", job.start_utc),
                   "--hours", str(job.scanned_hours or job.hours), "--out", out, "--yes"]
            env = self._env_for(job.backend)
            self._apply_overrides(job, out, env)   # generate override config if stage1/2/corr set
            log.info("replay job %s: %s", job.id, " ".join(cmd[2:]))
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd, env=env,
                    # GANON resolves its config/bank by RELATIVE path, so run from
                    # the pkg dir (same as wrapper_ganon_cli.bash). --out is absolute.
                    cwd=root,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                # Stream stdout live so a multi-minute run shows progress (per-hour
                # "N fire(s)" + each FIRE line) instead of a dead spinner. detect()
                # runs over a whole hour, so this is a real batch job.
                try:
                    await asyncio.wait_for(self._pump(proc, job, out),
                                           timeout=self._cfg.replay_timeout_s)
                except asyncio.TimeoutError:
                    proc.kill()
                    job.status = "error"
                    job.error = f"timed out after {self._cfg.replay_timeout_s}s"
                    return
                # Final structured parse from decisions.jsonl (authoritative WHEN it
                # has rows). Guard: never let an empty/partial file read WIPE the
                # decisions we already streamed from stdout FIRE lines — only replace
                # job.decisions if the file actually parsed some.
                dpath = os.path.join(out, "decisions.jsonl")
                if os.path.exists(dpath):
                    try:
                        with open(dpath) as fp:
                            parsed = [json.loads(line) for line in fp if line.strip()]
                    except Exception as e:  # pragma: no cover - malformed line
                        log.warning("replay job %s: decisions.jsonl parse failed: %s", job.id, e)
                        parsed = []
                    if parsed:
                        job.decisions = parsed[:500]
                job.decisions, job.trimmed = _within(job.decisions, job.start_utc,
                                                     job.end_utc)
                job.fires = len(job.decisions)
                if proc.returncode == 0:
                    job.status = "done"
                else:
                    job.status = "error"
                    # -9 = SIGKILL, almost always the container OOM-killing the run.
                    job.error = job.error or (
                        "killed (likely out of memory — try a shorter window)"
                        if proc.returncode == -9 else f"replay exited {proc.returncode}")
            except Exception as e:  # pragma: no cover
                job.status = "error"
                job.error = f"{type(e).__name__}: {e}"
                log.exception("replay job %s failed", job.id)
            finally:
                job.finished_ms = int(time.time() * 1000)
                _keep_images(job, out)      # must run BEFORE the temp dir goes
                shutil.rmtree(out, ignore_errors=True)

    async def _pump(self, proc, job, out) -> None:
        """Read the subprocess stdout line-by-line, surfacing live progress on
        the job (log_tail + a running fire count) so the UI isn't a dead spinner."""
        import re
        fire_re = re.compile(r"FIRE (\S+)\s+corr=([\d.]+)\s+prob_tp=(\S+)\s+([\d.]+)-([\d.]+)Hz\s+chunk=(\d+)")
        done_re = re.compile(r"processed (\d+) blobs?,.*?in ([\d.]+)s")
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            job.log_tail.append(line)
            if len(job.log_tail) > 80:
                job.log_tail = job.log_tail[-80:]
            m = fire_re.search(line)
            if m:
                tok = m.group(1)   # det UTC ("...Z") or "<blob>+<offset>s"
                off = re.search(r"\+([\d.]+)s$", tok)
                job.decisions.append({
                    "detection_utc": tok if ("T" in tok and tok.endswith("Z")) else None,
                    "start_s": float(off.group(1)) if off else None,
                    "correlation": float(m.group(2)),
                    "prob_tp": m.group(3), "min_freq_hz": float(m.group(4)),
                    "max_freq_hz": float(m.group(5)), "chunk_idx": int(m.group(6)),
                })
                job.fires = len(job.decisions)
            md = done_re.search(line)
            if md:
                job.blobs = int(md.group(1))
                job.proc_s = float(md.group(2))
        await proc.wait()

    def image_path(self, job_id: str, name: str) -> str | None:
        """Absolute path of one kept PNG, or None if it is not a file this job
        actually produced. Both halves matter: the name is matched against the
        job's OWN recorded list rather than trusted from the URL, which is what
        stops `..` or a guessed path escaping the directory."""
        job = self._jobs.get(job_id)
        if job is None or name not in job.images:
            return None
        p = os.path.join(PNG_BASE, job_id, name)
        return p if os.path.isfile(p) else None

    async def close(self) -> None:
        if self._catalog is not None:
            try:
                await self._client.close()
                await self._cred.close()
            except Exception:  # pragma: no cover
                pass
