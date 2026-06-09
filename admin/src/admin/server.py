"""Admin FastAPI app: status + registered pages, lifecycle commands, JSON APIs."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .config import Config
from .repos.detections import build_detection_repo
from .repos.devices import build_device_repo
from .repos.sensors import SensorsRepo

log = logging.getLogger("admin")

BASE_DIR = Path(__file__).parent

# Device lifecycle states + which transitions the UI offers.
STATES = ["active", "lost", "revoked", "wipe_requested"]
NEEDS_CONFIRM = {"revoked", "wipe_requested"}


def _fmt_ms(v) -> str:
    try:
        v = int(v)
    except (TypeError, ValueError):
        return "—"
    if not v:
        return "—"
    return datetime.fromtimestamp(v / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _fmt_dur(v) -> str:
    """Human duration. **Under 2 s shows milliseconds** ('847ms') — the in-cloud
    data-detect latency is sub-second, so seconds rounding hides it. >=2 s uses
    's' / 'm s' / 'h m'. '—' if missing/negative. Catches broadly (incl. Jinja
    Undefined for a field absent on the doc) so a missing latency never 500s."""
    try:
        f = float(v)
    except Exception:
        return "—"
    if f < 0:
        return "—"
    if f < 2.0:
        return f"{int(round(f * 1000))}ms"
    s = int(round(f))
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}m {sec}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def _resolve_user(request: Request, cfg: Config) -> str:
    # Container Apps Easy Auth (Entra) sets this header.
    email = request.headers.get("X-MS-CLIENT-PRINCIPAL-NAME")
    if email:
        return email
    if not cfg.require_auth:
        return "anonymous"
    raise HTTPException(status_code=401, detail="admin requires authenticated access")


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config()
    detections = build_detection_repo(cfg)
    devices = build_device_repo(cfg, detections)
    sensors = SensorsRepo(cfg)
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
    templates.env.filters["ms"] = _fmt_ms
    templates.env.filters["dur"] = _fmt_dur

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(
            level=getattr(logging, cfg.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        await detections.connect()
        await devices.connect()
        try:
            await sensors.connect()
        except Exception as e:
            log.warning("sensors heartbeat repo unavailable: %s", e)
        yield
        await sensors.close()
        await devices.close()
        await detections.close()

    app = FastAPI(title="Drone Sensor Admin", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        try:
            await detections.recent()
            return JSONResponse({"ready": True})
        except Exception as e:
            return JSONResponse({"ready": False, "error": str(e)}, status_code=503)

    # Status detection window: selectable day / month / all.
    WINDOWS = {"day": 86400, "month": 2592000, "all": 0}
    WINDOW_LABELS = {"day": "last 24h", "month": "last 30 days", "all": "all time"}

    @app.get("/", response_class=HTMLResponse)
    async def status_page(request: Request, window: str = "day"):
        _resolve_user(request, cfg)
        if window not in WINDOWS:
            window = "day"
        secs = WINDOWS[window]
        dets = await detections.recent(secs)
        voice = await detections.recent_voice(secs)
        det_total = await detections.count_recent(secs)
        return templates.TemplateResponse(
            request,
            "status.html",
            {
                "detections": dets[:100], "det_total": det_total, "det_shown": len(dets[:100]),
                "voice": voice[:100], "voice_total": len(voice), "cfg": cfg,
                "window": window, "windows": list(WINDOWS.keys()),
                "window_label": WINDOW_LABELS[window],
                "det_last_hour": await detections.count_recent(),
                "detections_source": detections.source, "devices_source": devices.source,
            },
        )

    @app.get("/sensors", response_class=HTMLResponse)
    async def sensors_page(request: Request):
        _resolve_user(request, cfg)
        sensor_list = await sensors.list_sensors()
        # Join SoH from the IoT Hub device twins (phones report battery/temp/RSSI;
        # Argos sensors have none). Best-effort — never block the liveness view.
        try:
            soh_by_id = {d["device_id"]: d for d in await devices.list_devices()}
        except Exception as e:  # pragma: no cover
            log.warning("sensors SoH join failed: %s", e)
            soh_by_id = {}
        for s in sensor_list:
            d = soh_by_id.get(s["device_id"]) or {}
            s["battery_percent"] = d.get("battery_percent")
            s["battery_temp_c"] = d.get("battery_temp_c")
            s["charging"] = d.get("charging")
            s["cell_rssi_dbm"] = d.get("cell_rssi_dbm")
            s["app_version"] = d.get("app_version")
        counts = {
            "online": sum(1 for s in sensor_list if s["online"] == "online"),
            "stale": sum(1 for s in sensor_list if s["online"] == "stale"),
            "offline": sum(1 for s in sensor_list if s["online"] == "offline"),
        }
        return templates.TemplateResponse(
            request,
            "sensors.html",
            {
                "sensors": sensor_list, "counts": counts, "total": len(sensor_list), "cfg": cfg,
                "det_last_hour": await detections.count_recent(),
                "detections_source": detections.source, "devices_source": devices.source,
            },
        )

    @app.get("/api/sensors", response_class=JSONResponse)
    async def sensors_api(request: Request):
        _resolve_user(request, cfg)
        return JSONResponse({"sensors": await sensors.list_sensors()})

    @app.get("/registered", response_class=HTMLResponse)
    async def registered_page(request: Request):
        _resolve_user(request, cfg)
        device_list = await devices.list_devices()
        return templates.TemplateResponse(
            request,
            "registered.html",
            {
                "devices": device_list, "states": STATES,
                "needs_confirm": NEEDS_CONFIRM, "can_command": devices.can_command, "cfg": cfg,
                "det_last_hour": await detections.count_recent(),
                "detections_source": detections.source, "devices_source": devices.source,
            },
        )

    @app.post("/devices/{device_id}/state")
    async def set_state(request: Request, device_id: str, state: str = Form(...)):
        user = _resolve_user(request, cfg)
        if state not in STATES:
            raise HTTPException(status_code=400, detail=f"invalid state {state}")
        log.info("user=%s set_state device=%s state=%s", user, device_id, state)
        if state == "wipe_requested":
            await devices.send_command(device_id, "wipe")
        else:
            await devices.set_state(device_id, state)
        return RedirectResponse("/registered", status_code=303)

    @app.get("/api/detections")
    async def api_detections(request: Request):
        _resolve_user(request, cfg)
        return JSONResponse(await detections.recent())

    @app.get("/api/devices")
    async def api_devices(request: Request):
        _resolve_user(request, cfg)
        return JSONResponse(await devices.list_devices())

    return app
