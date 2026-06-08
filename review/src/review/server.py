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
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .auth import AuthError, Authenticator
from .config import Config
import base64
import time

from .live import live_coverage, recent_devices, tap_bursts, window_bursts
from .repos import detections as det
from .repos.archive import ArchiveRepo
from .repos.catalog import CatalogRepo
from .repos.devices import build_device_repo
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


def _decode_burst(audio: bytes, sr_hint: int):
    """Decode one burst (clean FLAC from the resampler, or raw PCM) → int16 mono.
    Block-reads so a phone's bogus FLAC STREAMINFO frame-count doesn't break it."""
    import io
    import numpy as np
    import soundfile as sf
    try:
        with sf.SoundFile(io.BytesIO(audio)) as snd:
            blocks = []
            while True:
                b = snd.read(frames=65536, dtype="int16", always_2d=False)
                if len(b) == 0:
                    break
                blocks.append(b)
            sr = snd.samplerate
        return (np.concatenate(blocks) if blocks else np.zeros(0, dtype="int16")), sr
    except Exception:
        return np.frombuffer(audio, dtype="<i2"), sr_hint


def _mux_wav(bursts) -> tuple[bytes, int]:
    """Concatenate the window's bursts into one WAV (mono int16). (bytes, sample_rate)."""
    import io
    import numpy as np
    import soundfile as sf
    parts, sr = [], 8000
    for meta, audio in bursts:
        sr = int(meta.get("sample_rate") or sr)
        pcm, dsr = _decode_burst(audio, sr)
        if dsr:
            sr = int(dsr)
        if len(pcm):
            parts.append(pcm)
    pcm = np.concatenate(parts) if parts else np.zeros(0, dtype="int16")
    buf = io.BytesIO()
    sf.write(buf, pcm, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue(), sr


def _iso_to_ms(s: str | None):
    """ISO-8601 (e.g. 2026-04-15T19:00:00Z) → epoch ms, or None."""
    if not s:
        return None
    import datetime
    try:
        return int(datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except (TypeError, ValueError):
        return None


DETECTION_WINDOWS = {"hour": 3600, "day": 86400, "week": 604800, "month": 2592000, "year": 31536000}


def _window_kwargs(window: str | None, start: str | None, end: str | None) -> dict:
    """Map the detections time-range UI to recent() kwargs. Custom dates
    (YYYY-MM-DD, UTC, inclusive) win; else a named window; default day."""
    if start and end:
        import datetime
        try:
            s = datetime.datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
            e = (datetime.datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
                 + datetime.timedelta(days=1))
            return {"start_ms": int(s.timestamp() * 1000), "end_ms": int(e.timestamp() * 1000)}
        except ValueError:
            pass
    return {"window_seconds": DETECTION_WINDOWS.get(window or "day", 86400)}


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
    devices = build_device_repo(cfg)
    archive = ArchiveRepo(cfg)
    catalog = CatalogRepo(cfg)
    authn = Authenticator(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(
            level=getattr(logging, cfg.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        await detections.connect()
        await signatures.connect()
        try:
            await devices.connect()
        except Exception as e:  # iothub creds bad/missing — picker falls back to live
            log.warning("device repo connect failed (%s); picker will use live-stream fallback", e)
        try:
            await archive.connect()
        except Exception as e:
            log.warning("archive repo connect failed (%s); Hot availability disabled", e)
        try:
            await catalog.connect()
        except Exception as e:
            log.warning("catalog repo connect failed (%s); Cool/Archive availability disabled", e)
        yield
        await catalog.close()
        await archive.close()
        await devices.close()
        await signatures.close()
        await detections.close()

    app = FastAPI(title="Drone Sensor Review (QST)", docs_url=None, redoc_url=None, lifespan=lifespan)

    # The SPA assets are served un-hashed (index.html, app.js, styles.css). Without
    # this, browsers heuristically cache them and serve a STALE app.js after a
    # deploy (a new picker never shows up). `no-cache` = always revalidate via
    # ETag (cheap 304 when unchanged), so a redeploy is picked up on next load.
    @app.middleware("http")
    async def revalidate_static(request: Request, call_next):
        resp = await call_next(request)
        if not request.url.path.startswith("/api") and request.url.path not in ("/healthz", "/readyz"):
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp

    # Bearer-token auth gate (scaffold). A no-op while auth_mode="off" (default),
    # so this changes nothing until flipped to mock/keycloak. Gates HTTP /api/*.
    @app.middleware("http")
    async def auth_gate(request: Request, call_next):
        if authn.mode != "off" and request.url.path.startswith("/api"):
            try:
                request.state.claims = await authn.authenticate(request)
            except AuthError as e:
                return JSONResponse({"detail": f"unauthorized: {e}"}, status_code=401)
        return await call_next(request)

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
    async def api_detections(request: Request, site: str | None = None, model: str | None = None,
                             window: str = "day", start: str | None = None, end: str | None = None):
        _resolve_user(request, cfg)
        rows = await detections.recent(**_window_kwargs(window, start, end))
        if site:
            rows = [d for d in rows if d.get("site") == site]
        if model:
            rows = [d for d in rows if d.get("model_name") == model]
        # diagnostic: total docs in the store (no window) — is the validator writing?
        total = None
        try:
            if hasattr(detections, "total"):
                total = await detections.total()
        except Exception as e:
            total = f"error: {e}"
        return JSONResponse({"source": detections.source, "count": len(rows),
                             "window": window if not (start and end) else f"{start}…{end}",
                             "total_in_store": total, "detections": rows})

    @app.get("/api/detections/facets")
    async def api_facets(request: Request, window: str = "day", start: str | None = None, end: str | None = None):
        _resolve_user(request, cfg)
        return JSONResponse(det.facets(await detections.recent(**_window_kwargs(window, start, end))))

    @app.get("/api/map/detections")
    async def api_map_detections(request: Request, window: str = "day", start: str | None = None, end: str | None = None):
        _resolve_user(request, cfg)
        return JSONResponse({"points": det.geo_points(await detections.recent(**_window_kwargs(window, start, end)))})

    @app.get("/api/map/detections/timeseries")
    async def api_timeseries(request: Request, bucket_seconds: int = 60,
                             window: str = "day", start: str | None = None, end: str | None = None):
        _resolve_user(request, cfg)
        rows = await detections.recent(**_window_kwargs(window, start, end))
        return JSONResponse({"series": det.timeseries(rows, bucket_seconds)})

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

    # ---- time-window audio request (QST /stream/audio analog, recent tier) ----
    # Returns the bursts whose captured_ms falls in [start_ms, end_ms] for a
    # device, audio base64'd; the browser decodes + stitches + renders (same
    # browser-side-audio model as the live tap). Recent tier = Redis; deep
    # history (Blob archive) is a future tier — see /api/audio?tier=archive.
    @app.get("/api/audio")
    async def api_audio(request: Request, device_id: str | None = None, site: str | None = None,
                        start_time: str | None = None, end_time: str | None = None,
                        start_ms: int = 0, end_ms: int = 0, max_bursts: int = 1000,
                        format: str | None = None):
        _resolve_user(request, cfg)
        # ISO-8601 start_time/end_time (preferred) override epoch-ms.
        start_ms = _iso_to_ms(start_time) or start_ms
        end_ms = _iso_to_ms(end_time) or end_ms
        if not end_ms:
            end_ms = int(time.time() * 1000)
        if not start_ms:
            start_ms = end_ms - 60_000  # default: last 60s
        bursts = await window_bursts(cfg, device_id, site, start_ms, end_ms, max_bursts)
        # WAV when the client asks for it (`?format=wav` or `Accept: audio/wav`) —
        # one RIFF/WAV for the window, so a scipy.io.wavfile client works directly.
        want_wav = (format or "").lower() == "wav" or "audio/wav" in request.headers.get("accept", "").lower()
        if want_wav:
            wav, sr = _mux_wav(bursts)
            fn = (device_id or "audio").replace("/", "_")
            return Response(content=wav, media_type="audio/wav", headers={
                "x-sample-rate": str(sr),
                "x-burst-count": str(len(bursts)),
                "content-disposition": f'attachment; filename="{fn}.wav"',
            })
        return JSONResponse({
            "device_id": device_id, "site": site,
            "start_ms": start_ms, "end_ms": end_ms,
            "source": "redis", "count": len(bursts),
            "bursts": [{**m, "audio_b64": base64.b64encode(a).decode()} for m, a in bursts],
        })

    # ---- audio availability across Live(Redis) / Hot / Cool / Archive ----
    # Live = Redis buffer; Hot = online blob list (exact, small); Cool/Archive =
    # Cosmos catalog, age-derived (no blob walk / no rehydration).
    @app.get("/api/availability")
    async def api_availability(request: Request):
        _resolve_user(request, cfg)
        stages = ["Live", "Hot", "Cool", "Archive"]
        tiers: dict = {}
        sources: dict = {}
        # Live — Redis
        try:
            tiers["Live"] = await live_coverage(cfg)
            sources["Live"] = "redis"
        except Exception as e:
            log.warning("live coverage failed: %s", e)
            sources["Live"] = f"error: {e}"
        # Hot — blob list (filter the online tier out of the full listing)
        try:
            avail = await archive.availability()
            if avail.get("configured"):
                tiers["Hot"] = (avail.get("tiers", {}) or {}).get("Hot", {"blobs": 0, "bytes": 0, "devices": {}})
                sources["Hot"] = "blob-list"
            else:
                sources["Hot"] = "not configured"
        except Exception as e:
            log.warning("hot blob list failed: %s", e)
            sources["Hot"] = f"error: {e}"
        # Cool / Archive — Cosmos catalog (age-derived)
        try:
            cat = await catalog.coverage()
            for stage in ("Cool", "Archive"):
                tiers[stage] = cat.get(stage, {"blobs": 0, "bytes": 0, "devices": {}})
            sources["Cool"] = sources["Archive"] = "catalog (age-derived)" if catalog.configured else "not configured"
        except Exception as e:
            log.warning("catalog coverage failed: %s", e)
            sources["Cool"] = sources["Archive"] = f"error: {e}"
        # diagnostic: is the archiver actually indexing into the catalog?
        try:
            sources["catalog_docs"] = await catalog.count()
        except Exception as e:
            sources["catalog_docs"] = f"error: {e}"
        return JSONResponse({"configured": True, "stages": stages, "tiers": tiers, "sources": sources})

    # ---- device roster for the Multi picker (IoT Hub or live stream) ----
    @app.get("/api/devices/live")
    async def api_devices_live(request: Request):
        _resolve_user(request, cfg)
        try:
            return JSONResponse({
                "source": devices.source, "stream": cfg.live_stream,
                "devices": await devices.list_devices(),
            })
        except Exception as e:
            # IoT Hub hiccup → don't 500 the picker; fall back to live-stream devices.
            log.warning("device list (%s) failed: %s — falling back to live stream", devices.source, e)
            return JSONResponse({
                "source": "live-fallback", "stream": cfg.live_stream,
                "devices": await recent_devices(cfg),
            })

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
