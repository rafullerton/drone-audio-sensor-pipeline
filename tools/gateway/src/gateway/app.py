"""Middle-man gateway: phone -> (this) -> pipeline ``ingest``.

Speaks the SAME ``POST /v1/bursts`` contract the phone already uses, so pointing
a phone at the gateway is a config change (set its ingest URL to the gateway),
not a rebuild. The gateway authenticates the phone on the inbound leg, then
forwards the burst verbatim to ``ingest`` swapping in the single upstream
``PREFIX-*`` gateway token. The phone gets a fast 202 and never blocks on the
upstream hop (see relay.py).
"""
from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from .config import Config
from .relay import Relay

# Control-plane endpoints proxied SYNCHRONOUSLY (request -> response) to ingest.
# Unlike bursts (async-buffered), enrollment/rotation need the server's signed
# reply back to the phone. The relay stays opaque: it forwards the JWS bodies and
# returns ingest's signed responses verbatim, never parsing/minting them.
ENROLLMENT_PATHS = frozenset({"challenge", "register", "status", "rotate"})

log = logging.getLogger("gateway.app")

# Burst metadata headers passed through to ingest unchanged (Authorization is
# swapped for the upstream token; x-site/x-origin are honored only if the device
# isn't server-mapped on ingest — see the pipeline README).
FORWARD_HEADERS = (
    "x-device-id", "x-seq", "x-captured-ms", "x-sample-rate", "x-duration-ms",
    "x-codec", "x-origin", "x-site", "x-lat", "x-lon", "x-session-id",
    # Device signature (§5): the relay is opaque — it forwards the JWS verbatim
    # and never parses/mints it. Without this the signature is dropped and a
    # gateway-funneled phone can't be verified.
    "x-device-jws",
)


def owner_allows(owner: str, device_id: str) -> bool:
    """Owner matching, mirroring ingest: exact id, trailing-* prefix, or bare '*'."""
    if owner == "*":
        return True
    if owner.endswith("*"):
        return device_id.startswith(owner[:-1])
    return owner == device_id


def _check_inbound_auth(cfg: Config, authorization: str | None, device_id: str | None) -> None:
    if not cfg.inbound_tokens:
        return  # OPEN — only for a trusted private VPC / dev
    presented = authorization[7:] if authorization and authorization.startswith("Bearer ") else ""
    owner: str | None = None
    for tok, own in cfg.inbound_tokens.items():           # constant-time over all tokens
        if hmac.compare_digest(presented, tok):
            owner = own
    if owner is None:
        raise HTTPException(status_code=401, detail="unauthorized")
    if not owner_allows(owner, device_id or ""):
        raise HTTPException(status_code=403, detail="token not valid for this device")


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config()
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO))
    relay = Relay(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not cfg.upstream_url or not cfg.upstream_token:
            log.warning("GATEWAY_UPSTREAM_URL / GATEWAY_UPSTREAM_TOKEN not set — relays will fail")
        await relay.start()
        yield
        await relay.stop()

    app = FastAPI(title="phone-ingest gateway", docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.state.relay = relay

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        ready = bool(cfg.upstream_url and cfg.upstream_token)
        return JSONResponse({"ready": ready, "queue_depth": relay.depth},
                            status_code=200 if ready else 503)

    @app.get("/metrics")
    async def metrics() -> dict:
        return {**relay.metrics, "queue_depth": relay.depth, "queue_max": cfg.queue_max}

    @app.post("/v1/bursts")
    async def bursts(
        request: Request,
        authorization: str | None = Header(default=None),
        x_device_id: str | None = Header(default=None),
    ) -> JSONResponse:
        _check_inbound_auth(cfg, authorization, x_device_id)
        if not x_device_id:
            raise HTTPException(status_code=400, detail="missing x-device-id")
        if cfg.device_prefix and not x_device_id.startswith(cfg.device_prefix):
            raise HTTPException(status_code=403, detail=f"x-device-id outside gateway prefix '{cfg.device_prefix}'")
        body = await request.body()
        if not body:
            raise HTTPException(status_code=400, detail="empty body")
        if len(body) > cfg.max_body_bytes:
            raise HTTPException(status_code=413, detail="burst too large")
        headers = {h: request.headers[h] for h in FORWARD_HEADERS if h in request.headers}
        accepted = relay.enqueue(headers, body)
        # 202 Accepted: queued for relay (decouples the phone from the upstream
        # hop). 'accepted' is False only if the buffer was full and the oldest
        # burst was shed — still 202 so the phone stays current.
        return JSONResponse({"queued": True, "buffer_full": not accepted}, status_code=202)

    async def _proxy(target_path: str, request: Request) -> Response:
        body = await request.body()
        url = cfg.upstream_url.replace("/v1/bursts", target_path)
        ct = request.headers.get("content-type", "application/jose")
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.post(url, content=body, headers={"content-type": ct})
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"upstream: {exc}") from exc
        return Response(content=r.content, status_code=r.status_code,
                        media_type=r.headers.get("content-type", "application/json"))

    @app.post("/v1/enrollment/{path}")
    async def enrollment_proxy(path: str, request: Request) -> Response:
        if path not in ENROLLMENT_PATHS:
            raise HTTPException(status_code=404, detail="unknown enrollment path")
        return await _proxy(f"/v1/enrollment/{path}", request)

    @app.post("/v1/soh")
    async def soh_proxy(request: Request) -> Response:
        return await _proxy("/v1/soh", request)

    @app.post("/v1/device-config")
    async def device_config_proxy(request: Request) -> Response:
        return await _proxy("/v1/device-config", request)

    return app
