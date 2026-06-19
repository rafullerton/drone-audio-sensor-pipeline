"""FastAPI ingest app.

Endpoint: POST /v1/bursts
  - auth:    Authorization: Bearer <token>  (when INGEST_AUTH_TOKEN is set)
  - headers: x-device-id, x-seq, x-captured-ms, x-sample-rate, x-duration-ms,
             x-codec, x-origin, x-site, x-lat, x-lon, x-session-id (optional)
  - body:    FLAC (or raw PCM16) bytes

The header/body contract matches what the phone's AudioUploader sends. On
success the burst is XADD'd to the Redis stream and 202 is returned.
"""

from __future__ import annotations

import hmac
import logging

from fastapi import FastAPI, Header, HTTPException, Request, Response

from .config import Config
from .redis_sink import RedisSink

log = logging.getLogger("ingest.app")


def _f(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config()
    # Public endpoint — don't advertise the schema. openapi_url=None also disables
    # the /docs + /redoc UIs that render from it.
    app = FastAPI(title="drone-audio-ingest", version="0.1.0",
                  openapi_url=None, docs_url=None, redoc_url=None)
    sink = RedisSink(cfg)
    app.state.cfg = cfg
    app.state.sink = sink

    @app.on_event("startup")
    async def _startup() -> None:
        logging.basicConfig(
            level=getattr(logging, cfg.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        await sink.connect()

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        await sink.close()

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(response: Response) -> dict:
        ok = await sink.ping()
        if not ok:
            response.status_code = 503
        return {"redis": ok}

    @app.post("/v1/bursts", status_code=202)
    async def post_burst(
        request: Request,
        authorization: str | None = Header(default=None),
        x_device_id: str | None = Header(default=None),
        x_seq: str | None = Header(default=None),
        x_captured_ms: str | None = Header(default=None),
        x_sample_rate: str | None = Header(default=None),
        x_duration_ms: str | None = Header(default=None),
        x_codec: str | None = Header(default=None),
        x_origin: str | None = Header(default=None),
        x_site: str | None = Header(default=None),
        x_lat: str | None = Header(default=None),
        x_lon: str | None = Header(default=None),
        x_session_id: str | None = Header(default=None),
    ) -> dict:
        _check_auth(cfg, authorization, x_device_id)
        if not x_device_id:
            raise HTTPException(status_code=400, detail="missing x-device-id")

        body = await request.body()
        if not body:
            raise HTTPException(status_code=400, detail="empty body")
        if len(body) > cfg.max_body_bytes:
            raise HTTPException(status_code=413, detail="burst too large")

        # Site + origin are SERVER info: assigned here from the device id for
        # mapped devices (phones send neither), else the client header (feeders).
        site_label, origin = cfg.site_origin_for(x_device_id, x_site, x_origin)

        msg_id = await sink.publish_burst(
            device_id=x_device_id,
            session_id=x_session_id or "live",
            seq=int(x_seq or 0),
            sample_rate=int(x_sample_rate or 16000),
            codec=x_codec or "flac",
            duration_ms=int(x_duration_ms or 5000),
            captured_ms=int(x_captured_ms or 0),
            latitude=_f(x_lat),
            longitude=_f(x_lon),
            site_label=site_label,
            origin=origin,
            audio=body,
        )
        return {"id": msg_id.decode(), "bytes": len(body)}

    return app


def _check_auth(cfg: Config, authorization: str | None, device_id: str | None) -> None:
    """Per-device bearer auth. A valid token maps to an owner; unless the owner is
    the "*" gateway, the token only authorizes its own device (x-device-id must
    match), so one device's token can't be used to spoof another."""
    if not cfg.auth_tokens:
        return  # auth disabled (dev) — no tokens configured
    presented = authorization[7:] if authorization and authorization.startswith("Bearer ") else ""
    # Constant-time over every known token (no early break => match position
    # doesn't leak via timing); a hit records the bound owner.
    owner: str | None = None
    for tok, own in cfg.auth_tokens.items():
        if hmac.compare_digest(presented, tok):
            owner = own
    if owner is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    if not _owner_allows(owner, device_id or ""):
        # Valid token, wrong device — don't let a phone token post as another id.
        raise HTTPException(status_code=403, detail="token not valid for this device")


def _owner_allows(owner: str, device_id: str) -> bool:
    """owner matching: exact device id, or a trailing-* PREFIX (e.g. "ARGOS-SHAW-*"
    scopes a gateway token to a station namespace; bare "*" = any device)."""
    if owner.endswith("*"):
        return device_id.startswith(owner[:-1])
    return owner == device_id
