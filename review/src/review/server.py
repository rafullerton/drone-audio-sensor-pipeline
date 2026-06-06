"""Review FastAPI app — the QST analog as a single-process monolith.

One process serves the static SPA *and* its ``/api/*`` + the live WebSocket
(QST's own shape). Three capabilities:

  * GET  /api/ws/live          live spectral streaming (Redis fan-out tap → FLAC)
  * /api/detections, /facets, /map/...   detection browse / map / timeseries
  * /api/signatures (CRUD)     the signature library

NOTE: in production the SPA should be a built Vite/React bundle fronted by Azure
Static Web Apps / CDN (immutable caching) — keeping only /api + the WS on this
Container App. QST serves its bundle *through* the API with ``no-store`` (no
CDN); we deliberately leave room to not repeat that. This scaffold ships a
dependency-free vanilla SPA in ``static/`` so the cascade is demoable locally.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import Config
from .live import tap_bursts
from .repos import detections as det
from .repos.signatures import build_signature_repo

log = logging.getLogger("review")

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"

# Label vocabulary served to the SPA labeler (QST parity). Not hard-coded into
# the UI so it can evolve without a frontend rebuild.
LABEL_FIELDS = {
    "dropdowns": [
        {
            "key": "signalType", "label": "Signal Type",
            "options": ["acoustic_pattern", "harmonic_series", "impulse_event"],
        },
        {
            "key": "sourceType", "label": "Source Type",
            "options": ["ambient_environment", "mechanical_system", "biological", "unknown"],
        },
    ]
}


def _resolve_user(request: Request, cfg: Config) -> str:
    # Container Apps Easy Auth (Entra) sets this header.
    email = request.headers.get("X-MS-CLIENT-PRINCIPAL-NAME")
    if email:
        return email
    if not cfg.require_auth:
        return "anonymous"
    raise HTTPException(status_code=401, detail="review requires authenticated access")


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config()
    detections = det.build_detection_repo(cfg)
    signatures = build_signature_repo(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(
            level=getattr(logging, cfg.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        await detections.connect()
        await signatures.connect()
        yield
        await signatures.close()
        await detections.close()

    app = FastAPI(title="Drone Sensor Review (QST)", docs_url=None, redoc_url=None, lifespan=lifespan)

    # ---- health ----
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

    # ---- config ----
    @app.get("/api/config/map")
    async def config_map() -> dict:
        return {
            "tile_style_url": cfg.map_tile_style_url,
            "default_center": [cfg.map_default_lon, cfg.map_default_lat],
            "default_zoom": cfg.map_default_zoom,
        }

    @app.get("/api/config/label-fields")
    async def config_label_fields() -> dict:
        return LABEL_FIELDS

    # ---- detection browse / map / facets / timeseries ----
    @app.get("/api/detections")
    async def api_detections(request: Request, site: str | None = None, model: str | None = None):
        _resolve_user(request, cfg)
        rows = await detections.recent()
        if site:
            rows = [d for d in rows if d.get("site") == site]
        if model:
            rows = [d for d in rows if d.get("model_name") == model]
        return JSONResponse({"source": detections.source, "count": len(rows), "detections": rows})

    @app.get("/api/detections/facets")
    async def api_facets(request: Request):
        _resolve_user(request, cfg)
        return JSONResponse(det.facets(await detections.recent()))

    @app.get("/api/map/detections")
    async def api_map_detections(request: Request):
        _resolve_user(request, cfg)
        return JSONResponse({"points": det.geo_points(await detections.recent())})

    @app.get("/api/map/detections/timeseries")
    async def api_timeseries(request: Request, bucket_seconds: int = 60):
        _resolve_user(request, cfg)
        return JSONResponse({"series": det.timeseries(await detections.recent(), bucket_seconds)})

    # ---- signature library (CRUD) ----
    @app.get("/api/signatures")
    async def list_signatures(request: Request, site: str | None = None):
        _resolve_user(request, cfg)
        return JSONResponse(await signatures.list(site=site))

    @app.get("/api/signatures/{sig_id}")
    async def get_signature(request: Request, sig_id: str):
        _resolve_user(request, cfg)
        sig = await signatures.get(sig_id)
        if not sig:
            raise HTTPException(status_code=404, detail="signature not found")
        return JSONResponse(sig)

    @app.post("/api/signatures")
    async def upsert_signature(request: Request):
        user = _resolve_user(request, cfg)
        doc = await request.json()
        if not isinstance(doc, dict):
            raise HTTPException(status_code=400, detail="body must be a signature object")
        rec = await signatures.upsert(doc)
        log.info("user=%s upsert signature id=%s site=%s", user, rec["id"], rec.get("site"))
        return JSONResponse(rec, status_code=201)

    @app.delete("/api/signatures/{sig_id}")
    async def delete_signature(request: Request, sig_id: str):
        user = _resolve_user(request, cfg)
        ok = await signatures.delete(sig_id)
        if not ok:
            raise HTTPException(status_code=404, detail="signature not found")
        log.info("user=%s delete signature id=%s", user, sig_id)
        return JSONResponse({"deleted": sig_id})

    # ---- live spectral streaming (WebSocket fan-out tap) ----
    @app.websocket("/api/ws/live")
    async def ws_live(ws: WebSocket):
        # Easy Auth terminates upstream; query filters scope the tap.
        device_id = ws.query_params.get("device_id")
        site = ws.query_params.get("site")
        await ws.accept()
        log.info("live tap opened device=%s site=%s stream=%s", device_id, site, cfg.live_stream)
        try:
            async for meta, audio in tap_bursts(cfg, device_id, site):
                if meta is None:
                    # idle tick — probe liveness so a gone client tears down promptly
                    await ws.send_json({"type": "tick"})
                    continue
                await ws.send_json(meta)
                await ws.send_bytes(audio)
        except WebSocketDisconnect:
            log.info("live tap closed device=%s", device_id)
        except Exception as e:  # pragma: no cover
            log.warning("live tap error device=%s: %s", device_id, e)

    # ---- static SPA (served last so /api and /healthz win) ----
    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")

    return app
