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

import asyncio
import hashlib
import hmac
import json
import logging
import time

from fastapi import FastAPI, Header, HTTPException, Request, Response

from . import codewords
from .config import Config
from .detections import DetectionWriter
from .enrollment import EnrollmentError, EnrollmentService, STATUS_ACTIVE, STATUS_PENDING
from .redis_sink import RedisSink, ReplayRejected
from .registry import CachedKeyResolver
from .mag_anomaly import MagAnomalyWriter, detect_and_build
from .mag_store import MagBlobStore, resolve_sensor
from .soh_history import KNOWN_KIT, monitor_soh_docs
from .verify import BurstVerifier, VerificationError

log = logging.getLogger("ingest.app")


def _f(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def create_app(
    cfg: Config | None = None,
    resolver: CachedKeyResolver | None = None,
    sink: RedisSink | None = None,
    enrollment: EnrollmentService | None = None,
    soh_history=None,
    detections_container=None,
    mag_anomalies_container=None,
) -> FastAPI:
    cfg = cfg or Config()
    # Public endpoint — don't advertise the schema. openapi_url=None also disables
    # the /docs + /redoc UIs that render from it.
    app = FastAPI(title="drone-audio-ingest", version="0.1.0",
                  openapi_url=None, docs_url=None, redoc_url=None)
    sink = sink if sink is not None else RedisSink(cfg)
    app.state.cfg = cfg
    app.state.sink = sink
    # Signature verification is active only when turned on AND a key resolver is
    # wired (the Cosmos-backed registry; a CachedKeyResolver in tests). Without
    # one, bursts are published unsigned (signature_verified=0) as before.
    app.state.verifier = BurstVerifier(resolver) if resolver is not None else None
    app.state.enrollment = enrollment
    # Magnetometer frames go straight to Blob (see mag_store.py). Disabled — and
    # loudly logged per frame — until MAG_STORAGE_* is configured, so a deploy
    # that forgets the credential is visible rather than silently discarding.
    # Refreshed by the gov SoH sweep; empty until then, in which case /v1/mag
    # falls back to KNOWN_KIT and then the monitor's own id.
    app.state.sensor_pairs = {}
    # device_id -> site, from `sensors:audio` (see the sweep). Empty until the
    # first sweep, in which case a gov sensor's events go out UNSTAMPED rather
    # than mis-stamped.
    app.state.sensor_sites = {}
    app.state.mag_store = MagBlobStore(
        account=cfg.mag_storage_account, key=cfg.mag_storage_key,
        container=cfg.mag_container, prefix=cfg.mag_prefix,
        suffix=cfg.mag_blob_suffix,
    )
    # Edge-detection writer (Stillhouse): detections stream + best-effort Cosmos
    # mirror. The Cosmos container is optional — without it, edge detections still
    # reach TAK via the stream, just not the admin dashboard.
    app.state.detection_writer = DetectionWriter(sink, cfg, detections_container)
    # Magnetometer anomaly events. COSMOS ONLY — no Redis ring and no blob of its
    # own: the waveform is already durable under mag/, and this is a small derived
    # summary (sensor, time, duration, peak, azimuth). Disabled -> frames still
    # store exactly as before.
    app.state.mag_anomaly_writer = MagAnomalyWriter(mag_anomalies_container)

    @app.on_event("startup")
    async def _startup() -> None:
        logging.basicConfig(
            level=getattr(logging, cfg.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        await sink.connect()
        # Admin-created sites (Redis `sites:registry`) must route through the edge
        # stamping path exactly like a hardcoded site — else a new site's bursts get
        # the wrong site/org. Block the first request on an initial load, then watch.
        import redis.asyncio as aioredis
        app.state.site_registry_redis = aioredis.from_url(cfg.redis_url, decode_responses=True)
        await _load_site_registry(app.state.site_registry_redis)
        app.state.site_registry_task = asyncio.create_task(
            _site_registry_sweep(app.state.site_registry_redis))
        # Gov stations get their SoH into sensors:soh from the blob receiver (they
        # have no signed /v1/soh), so nothing wrote their HISTORY docs and the
        # admin's history panels were empty for the whole OCONUS fleet. Sweep the
        # hash and upsert advanced heartbeats — ingest owns soh_history, so gov
        # history lives beside the phone docs with the same schema/idempotent ids.
        if soh_history is not None:
            app.state.gov_soh_task = asyncio.create_task(_gov_soh_sweep())

    async def _load_site_registry(client) -> None:
        """Merge the admin-created `sites:registry` into the in-process site maps so
        an admin-added site routes here like a hardcoded one. Best-effort: on any
        failure the hardcoded baseline stays in force (never blocks ingest)."""
        try:
            raw = await client.hgetall("sites:registry")
            sites: dict = {}
            for name, blob in (raw or {}).items():
                try:
                    sites[name] = json.loads(blob)
                except (TypeError, ValueError):
                    continue  # skip a corrupt row, keep the rest
            orgs = sorted(await client.smembers("sites:registry:orgs") or [])
            codewords.load_site_registry(sites, orgs)
        except Exception as exc:  # noqa: BLE001 — registry is additive; degrade safe
            logging.getLogger("ingest.site_registry").warning(
                "site registry load failed: %s", exc)

    async def _site_registry_sweep(client) -> None:
        """Re-read the registry every 120s so an admin-created site propagates to a
        long-running ingest replica without a redeploy. Each replica keeps its own
        in-process copy from the shared hash — read-only, idempotent, no lock."""
        log = logging.getLogger("ingest.site_registry")
        log.info("site registry watcher up (120s cadence)")
        while True:
            await asyncio.sleep(120)
            await _load_site_registry(client)

    async def _gov_soh_sweep() -> None:
        import redis.asyncio as aioredis

        last: dict[str, int] = {}
        client = aioredis.from_url(cfg.redis_url, decode_responses=True)
        log = logging.getLogger("ingest.gov_soh")
        log.info("gov SoH history sweeper up (60s cadence)")
        while True:
            try:
                # One sweeper across scaled replicas (docs are idempotent by id,
                # the lock just avoids duplicate Cosmos writes).
                if await client.set("gov:soh_sweep_lock", "1", nx=True, ex=55):
                    raw = await client.hgetall("sensors:soh")
                    wrote = 0
                    for dev, blob in raw.items():
                        try:
                            d = json.loads(blob)
                        except (TypeError, ValueError):
                            continue
                        if d.get("deviceType") != "ENSCO station":
                            continue  # phones write history via signed /v1/soh
                        ts = d.get("sohReportedAtMs")
                        if not isinstance(ts, (int, float)) or last.get(dev) == int(ts):
                            continue
                        d.setdefault("captured_ms", int(ts))
                        await asyncio.to_thread(soh_history.write, dev, d)
                        last[dev] = int(ts)
                        wrote += 1
                    # Monitor-attributed SoH: a sensor that reports no self-SoH (an MV
                    # station) gets its health from a co-located Gauger — admin pairs
                    # them in `sensors:pairing`. Write the Gauger's SoH to the STATION's
                    # history so every sensor (not just self-reporters) has SoH, and its
                    # archive manifest embeds it. Keyed sensor<-monitor so a station that
                    # ALSO self-reports keeps both sources.
                    pairs = await client.hgetall("sensors:pairing")
                    # /v1/mag files frames under the sensor a monitor watches and
                    # needs the same map. This sweep already refreshes it ~every
                    # 60 s, so cache it here instead of paying a Redis round-trip
                    # on every frame (25/min fleet-wide).
                    app.state.sensor_pairs = pairs
                    # Gov/OWA stations (EJ*, EP*, GW*) are NOT in the static
                    # device_map — their site is registered in `sensors:audio` by
                    # the gov worker at routing time. Without this, site_origin_for
                    # falls through to the empty default and a Jordan station gets
                    # stamped into the wrong org. Cached on the same 60 s sweep as
                    # the pairings, for the same reason.
                    try:
                        audio = await client.hgetall("sensors:audio")
                        sites = {}
                        for dev, blob in (audio or {}).items():
                            try:
                                sites[dev] = json.loads(blob).get("site") or ""
                            except (TypeError, ValueError):
                                continue
                        app.state.sensor_sites = sites
                    except Exception as exc:  # noqa: BLE001 — additive; degrade safe
                        log.warning("sensors:audio site cache failed: %s", exc)
                    for sensor_id, doc in monitor_soh_docs(raw, pairs, KNOWN_KIT):
                        ts = int(doc["captured_ms"])
                        key = f"{sensor_id}<-{doc['monitor_id']}"
                        if last.get(key) == ts:
                            continue
                        await asyncio.to_thread(soh_history.write, sensor_id, doc)
                        last[key] = ts
                        wrote += 1
                    if wrote:
                        log.info("gov SoH history: %d station+monitor heartbeats", wrote)
            except Exception as exc:  # noqa: BLE001 — sweeper must never die
                log.warning("gov SoH sweep failed: %s", exc)
            await asyncio.sleep(60)

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        task = getattr(app.state, "gov_soh_task", None)
        if task is not None:
            task.cancel()
        reg_task = getattr(app.state, "site_registry_task", None)
        if reg_task is not None:
            reg_task.cancel()
        reg_redis = getattr(app.state, "site_registry_redis", None)
        if reg_redis is not None:
            try:
                await reg_redis.aclose()
            except Exception:  # noqa: BLE001
                pass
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

    @app.get("/v1/ota-apk/{blob:path}")
    async def ota_apk(blob: str, e: str = "", t: str = "") -> Response:
        """Serve an OTA APK from blob storage to phones that reach THIS host but
        not the blob host (roaming Patrick R&D units). Gated by an HMAC token that
        ota_converge mints (signed over ``blob:expiry_ms``); disabled (404) unless
        OTA_PROXY_SECRET + storage creds are configured, so it's inert by default."""
        if not (cfg.ota_proxy_secret and cfg.ota_storage_account and cfg.ota_storage_key):
            raise HTTPException(status_code=404, detail="not found")
        try:
            exp_ms = int(e)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=403, detail="bad token") from exc
        if exp_ms < int(time.time() * 1000):
            raise HTTPException(status_code=403, detail="expired")
        expected = hmac.new(cfg.ota_proxy_secret.encode(), f"{blob}:{e}".encode(),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, t or ""):
            raise HTTPException(status_code=403, detail="bad token")
        try:
            from azure.storage.blob import BlobClient
            account_url = f"https://{cfg.ota_storage_account}.blob.{cfg.ota_blob_suffix}"
            bc = BlobClient(account_url=account_url, container_name=cfg.ota_apks_container,
                            blob_name=blob, credential=cfg.ota_storage_key)
            data = await asyncio.to_thread(lambda: bc.download_blob().readall())
        except Exception as exc:  # noqa: BLE001 — treat any fetch failure as 502
            log.warning("ota-apk fetch failed for %s: %s", blob, exc)
            raise HTTPException(status_code=502, detail="blob fetch failed") from exc
        return Response(content=data, media_type="application/vnd.android.package-archive")

    @app.post("/v1/bursts", status_code=202)
    async def post_burst(
        request: Request,
        authorization: str | None = Header(default=None),
        x_device_jws: str | None = Header(default=None),
        x_relay_route: str | None = Header(default=None),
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
        # Signed-fleet devices (enforced prefix + JWS) authenticate by signature,
        # not a bearer token; everything else still needs a valid token.
        _check_auth(cfg, authorization, x_device_id,
                    signed=bool(x_device_jws) and cfg.must_sign(x_device_id or ""))

        body = await request.body()
        if not body:
            raise HTTPException(status_code=400, detail="empty body")
        if len(body) > cfg.max_body_bytes:
            raise HTTPException(status_code=413, detail="burst too large")

        verifier = app.state.verifier
        # transport is derived from the relay (server-side), never trusted from a
        # phone; "direct" when no relay forwarded it.
        transport = (x_relay_route or "direct")

        # Verify when a JWS is present and verification is on. Under ENFORCE a bad
        # signature is fatal (401); under SHADOW (verify on, require off) it is
        # logged and the burst is published UNSIGNED — shadow never drops traffic,
        # so a not-yet-enrolled phone keeps flowing while we observe verify rates.
        vb = None
        if cfg.verify_signature and verifier is not None and x_device_jws:
            try:
                vb = verifier.verify(x_device_jws, body)
            except VerificationError as exc:
                if cfg.require_signature:
                    raise HTTPException(status_code=401, detail=f"signature: {exc}") from exc
                log.warning("shadow: signature verify failed; publishing unsigned: %s", exc)
            except Exception as exc:  # noqa: BLE001 — registry/Cosmos/auth failure
                # Infra failure (e.g. registry unreachable). Enforce fails CLOSED
                # (503); shadow never drops — publish unsigned and keep flowing.
                if cfg.require_signature:
                    raise HTTPException(status_code=503, detail="verification unavailable") from exc
                log.error("shadow: verification error; publishing unsigned: %s", exc)

        # PER-ORIGIN ENFORCE: a burst from a signed-fleet device (e.g. GRANITE-*)
        # MUST carry a valid signature; token-auth feeders (ARGOS-SH*) keep flowing
        # unsigned. The effective id is the signed manifest's when verified, else
        # the header. Uses the atomic replay path when enforced.
        effective_id = vb.device_id if vb is not None else (x_device_id or "")
        if cfg.must_sign(effective_id):
            if vb is None:
                raise HTTPException(status_code=401, detail="signature required for this device")
            site_label, origin = cfg.site_origin_for(vb.device_id, None, None)
            try:
                msg_id = await sink.publish_burst_verified(
                    stream_key=cfg.stream_for_site(site_label),
                    device_id=vb.device_id, session_id=x_session_id or "live",
                    seq=vb.sequence, sample_rate=vb.sample_rate, codec=vb.codec,
                    duration_ms=vb.duration_ms, captured_ms=vb.captured_ms,
                    latitude=vb.latitude, longitude=vb.longitude, altitude=vb.altitude,
                    site_label=site_label, origin=origin, audio=body,
                    message_id=vb.message_id, boot_id=vb.boot_id, kid=vb.kid,
                    transport=transport,
                )
            except ReplayRejected as exc:
                raise HTTPException(status_code=409, detail=f"replay: {exc.reason}") from exc
            await sink.set_key_state(vb.device_id, "verified", vb.expires_at, vb.enrolled_at)
            return {"id": msg_id.decode(), "bytes": len(body), "verified": True}

        # SHADOW: a verified burst is stamped signature_verified=1 (authoritative
        # identity/location from the manifest) but published via the plain path —
        # no replay enforcement, nothing dropped.
        if vb is not None:
            site_label, origin = cfg.site_origin_for(vb.device_id, None, None)
            msg_id = await sink.publish_burst(
                stream_key=cfg.stream_for_site(site_label),
                device_id=vb.device_id, session_id=x_session_id or "live",
                seq=vb.sequence, sample_rate=vb.sample_rate, codec=vb.codec,
                duration_ms=vb.duration_ms, captured_ms=vb.captured_ms,
                latitude=vb.latitude, longitude=vb.longitude, altitude=vb.altitude,
                site_label=site_label, origin=origin, audio=body,
                message_id=vb.message_id, boot_id=vb.boot_id, kid=vb.kid,
                signature_verified=True, transport=transport,
            )
            await sink.set_key_state(vb.device_id, "verified", vb.expires_at, vb.enrolled_at)
            return {"id": msg_id.decode(), "bytes": len(body), "verified": True}

        # No (valid) signature: unsigned publish (legacy / pre-enrollment).
        if not x_device_id:
            raise HTTPException(status_code=400, detail="missing x-device-id")
        # Site + origin are SERVER info: assigned here from the device id for
        # mapped devices (phones send neither), else the client header (feeders).
        site_label, origin = cfg.site_origin_for(x_device_id, x_site, x_origin)
        msg_id = await sink.publish_burst(
            stream_key=cfg.stream_for_site(site_label),
            device_id=x_device_id, session_id=x_session_id or "live",
            seq=int(x_seq or 0), sample_rate=int(x_sample_rate or 16000),
            codec=x_codec or "flac", duration_ms=int(x_duration_ms or 5000),
            captured_ms=int(x_captured_ms or 0), latitude=_f(x_lat), longitude=_f(x_lon),
            site_label=site_label, origin=origin, audio=body, transport=transport,
        )
        # A JWS that was present but didn't verify => 'failed' (red); none => 'unsigned' (yellow).
        await sink.set_key_state(x_device_id, "failed" if x_device_jws else "unsigned")
        return {"id": msg_id.decode(), "bytes": len(body), "verified": False}

    # Signed SoH (the IoT-twin SoH replacement). The phone POSTs a compact JWS
    # (its SoH manifest signed by its key); we verify it and store the SoH fields
    # to Redis for the admin. Runs alongside IoT during the cutover.
    @app.post("/v1/soh", status_code=202)
    async def post_soh(request: Request) -> dict:
        jws = (await request.body()).decode("ascii", "replace")
        verifier = app.state.verifier
        if not (cfg.verify_signature and verifier is not None):
            raise HTTPException(status_code=503, detail="soh verification not configured")
        try:
            vb = verifier.verify_signed(jws)
        except VerificationError as exc:
            raise HTTPException(status_code=401, detail=f"soh signature: {exc}") from exc
        # Keep only the SoH fields (drop envelope keys); device_id is authoritative.
        drop = {"v", "type", "device_id", "captured_ms", "audio_sha256"}
        soh = {k: v for k, v in vb.payload.items() if k not in drop}
        soh["captured_ms"] = vb.payload.get("captured_ms")
        soh["signature_verified"] = True
        await sink.set_soh(vb.device_id, soh)
        # Stamp the Barrel Proof stoplight green from the SoH path too. Edge sensors
        # (Stillhouse) sign SoH but stream no bursts/detections, so without this they
        # show yellow ("unsigned") despite being fully signed. Same call the burst +
        # detection paths make.
        await sink.set_key_state(vb.device_id, "verified", vb.expires_at, vb.enrolled_at)
        # History time series (Cosmos soh_history, 90-day TTL) — best-effort and
        # off the event loop (sync SDK); a Cosmos hiccup never fails the 202.
        if soh_history is not None:
            await asyncio.to_thread(soh_history.write, vb.device_id, soh)
        return {"device_id": vb.device_id, "stored": True}

    # ---- Edge-detection plane (Stillhouse) — bypasses the cascade -----------
    # A device that runs the detector on-board posts its signed DECISION here; the
    # cloud does not re-detect. The message → `detections` stream (TAK) + Cosmos
    # (admin). Same Barrel Proof signature path as /v1/soh (verify_signed).
    @app.post("/v1/detections", status_code=202)
    async def post_detection(request: Request) -> dict:
        jws = (await request.body()).decode("ascii", "replace")
        verifier = app.state.verifier
        if not (cfg.verify_signature and verifier is not None):
            raise HTTPException(status_code=503, detail="detection verification not configured")
        try:
            vb = verifier.verify_signed(jws)
        except VerificationError as exc:
            raise HTTPException(status_code=401, detail=f"detection signature: {exc}") from exc
        # Per-origin enforce: a signed-fleet device MUST be signed (verify_signed
        # already proved it). Publish the decision.
        stream_id = await app.state.detection_writer.publish(
            device_id=vb.device_id, payload=vb.payload, verified=True,
        )
        await sink.set_key_state(vb.device_id, "verified", vb.expires_at, vb.enrolled_at)
        return {"device_id": vb.device_id, "event_id": vb.payload.get("event_id"),
                "id": stream_id, "verified": True}

    # Pre-vetted audio SEGMENT (the event audio behind an edge detection). Same
    # header/body contract as /v1/bursts, but routed to `audio_segments` — a ring
    # NOTHING but the archiver reads, so it never touches the detector, Specter,
    # resampler, or voice gate (bypass by construction). Archived verbatim.
    @app.post("/v1/segments", status_code=202)
    async def post_segment(
        request: Request,
        authorization: str | None = Header(default=None),
        x_device_jws: str | None = Header(default=None),
        x_relay_route: str | None = Header(default=None),
        x_device_id: str | None = Header(default=None),
        x_seq: str | None = Header(default=None),
        x_captured_ms: str | None = Header(default=None),
        x_sample_rate: str | None = Header(default=None),
        x_duration_ms: str | None = Header(default=None),
        x_codec: str | None = Header(default=None),
        x_session_id: str | None = Header(default=None),
    ) -> dict:
        _check_auth(cfg, authorization, x_device_id,
                    signed=bool(x_device_jws) and cfg.must_sign(x_device_id or ""))
        body = await request.body()
        if not body:
            raise HTTPException(status_code=400, detail="empty body")
        if len(body) > cfg.max_body_bytes:
            raise HTTPException(status_code=413, detail="segment too large")
        transport = (x_relay_route or "direct")
        verifier = app.state.verifier

        vb = None
        if cfg.verify_signature and verifier is not None and x_device_jws:
            try:
                vb = verifier.verify(x_device_jws, body)
            except VerificationError as exc:
                if cfg.require_signature:
                    raise HTTPException(status_code=401, detail=f"signature: {exc}") from exc
                log.warning("segment: shadow signature verify failed: %s", exc)
        effective_id = vb.device_id if vb is not None else (x_device_id or "")
        if cfg.must_sign(effective_id) and vb is None:
            raise HTTPException(status_code=401, detail="signature required for this device")
        if not effective_id:
            raise HTTPException(status_code=400, detail="missing x-device-id")

        did = vb.device_id if vb is not None else x_device_id
        site_label, origin = cfg.site_origin_for(did, None, None)
        msg_id = await sink.publish_segment(
            device_id=did, session_id=x_session_id or "event",
            seq=(vb.sequence if vb else int(x_seq or 0)),
            sample_rate=(vb.sample_rate if vb else int(x_sample_rate or 16000)),
            codec=(vb.codec if vb else (x_codec or "flac")),
            duration_ms=(vb.duration_ms if vb else int(x_duration_ms or 5000)),
            captured_ms=(vb.captured_ms if vb else int(x_captured_ms or 0)),
            latitude=(vb.latitude if vb else None), longitude=(vb.longitude if vb else None),
            altitude=(vb.altitude if vb else None),
            site_label=site_label, origin=origin, audio=body,
            message_id=(vb.message_id if vb else ""), boot_id=(vb.boot_id if vb else ""),
            kid=(vb.kid if vb else ""), signature_verified=vb is not None, transport=transport,
        )
        if vb is not None:
            await sink.set_key_state(vb.device_id, "verified", vb.expires_at, vb.enrolled_at)
        return {"id": msg_id.decode(), "bytes": len(body), "verified": vb is not None}

    # Magnetometer frames (Gauger GG 1.22+). A 50 Hz x 3-axis time series arrives as
    # ONE gzipped int16 frame per minute, NOT as SoH JSON — at this rate JSON inside
    # the JWS would be ~39x larger than the binary body.
    #
    # Additive by construction: a pre-1.22 Gauger never calls this, so old and new
    # units coexist with no dual-format parsing anywhere. The body rides the SAME
    # signed-manifest contract as a burst (bound by `audio_sha256`, which is what
    # verify() looks up — the verifier is untouched), but publishes to its OWN ring
    # so no audio consumer can be handed a frame it would try to FLAC-decode.
    @app.post("/v1/mag", status_code=202)
    async def post_mag(
        request: Request,
        authorization: str | None = Header(default=None),
        x_device_jws: str | None = Header(default=None),
        x_relay_route: str | None = Header(default=None),
        x_device_id: str | None = Header(default=None),
        x_seq: str | None = Header(default=None),
        x_captured_ms: str | None = Header(default=None),
        x_sample_rate: str | None = Header(default=None),
        x_duration_ms: str | None = Header(default=None),
        x_codec: str | None = Header(default=None),
    ) -> dict:
        _check_auth(cfg, authorization, x_device_id,
                    signed=bool(x_device_jws) and cfg.must_sign(x_device_id or ""))
        body = await request.body()
        if not body:
            raise HTTPException(status_code=400, detail="empty body")
        if len(body) > cfg.max_body_bytes:
            raise HTTPException(status_code=413, detail="mag frame too large")
        transport = (x_relay_route or "direct")
        verifier = app.state.verifier

        vb = None
        if cfg.verify_signature and verifier is not None and x_device_jws:
            try:
                vb = verifier.verify(x_device_jws, body)
            except VerificationError as exc:
                if cfg.require_signature:
                    raise HTTPException(status_code=401, detail=f"signature: {exc}") from exc
                log.warning("mag: shadow signature verify failed: %s", exc)
        effective_id = vb.device_id if vb is not None else (x_device_id or "")
        if cfg.must_sign(effective_id) and vb is None:
            raise HTTPException(status_code=401, detail="signature required for this device")
        if not effective_id:
            raise HTTPException(status_code=400, detail="missing x-device-id")

        # Capture-quality fields live in the SIGNED manifest when present, so they
        # cannot be spoofed by a header on an otherwise-signed frame.
        p = vb.payload if vb is not None else {}
        codec = (str(p.get("codec") or "") or x_codec or "mag-i16-gz")
        captured_ms = (int(p.get("captured_ms") or 0) or int(x_captured_ms or 0)
                       or int(time.time() * 1000))

        # The manifest is stored BESIDE the body because the body alone is
        # undecodable: a reader needs codec/layout/samples/scale, and above all
        # sample_rate — a mag-i16-flac header may DECLARE 8000 when the truth is
        # 50, so trusting it is wrong by 160x. Persist what the device signed,
        # not a re-derived subset, so no field is lost on the way to storage.
        # File the frame under the SENSOR this monitor watches, not the monitor's
        # own name. A Gauger is bolted to a gov station and its magnetometer is
        # measuring THAT station's environment, so BENCH-043's frames belong to
        # GW0F4. Same precedence soh_history already uses to attribute a monitor's
        # SoH to its sensor: sensors:pairing (co-location) wins, KNOWN_KIT is the
        # static fallback. Unpaired falls back to the monitor id rather than
        # dropping the frame — the device has no retry, so a drop is permanent.
        pairs = getattr(app.state, "sensor_pairs", None) or {}
        sensor_id = resolve_sensor(effective_id, pairs, KNOWN_KIT)

        manifest = dict(p) if p else {}
        manifest.setdefault("codec", codec)
        manifest.setdefault("captured_ms", captured_ms)
        manifest.update({
            "device_id": sensor_id,
            "monitor_id": effective_id,
            "mag_source": "gauger" if sensor_id != effective_id else "self",
            "signature_verified": vb is not None,
            "kid": (vb.kid if vb else ""),
            "received_ms": int(time.time() * 1000),
            "transport": transport,
            "bytes": len(body),
        })

        blob_path = ""
        store = app.state.mag_store
        if store is not None and store.enabled:
            try:
                blob_path = await store.write(
                    device_id=sensor_id, captured_ms=captured_ms,
                    codec=codec, body=body, manifest=manifest,
                )
            except Exception as exc:  # noqa: BLE001 — best-effort, never 5xx
                # The device holds frames in memory with no spool and no retry, so
                # failing the request would lose the frame anyway; and this POST
                # rides the same client as the SoH heartbeat, which must not become
                # collateral damage of a storage hiccup.
                log.warning("mag: blob write failed for %s: %s", effective_id, exc)
        else:
            log.warning("mag: storage not configured; frame from %s DISCARDED",
                        effective_id)

        # Anomaly detection: decode a COPY, summarise any excursion above the
        # noise floor, upsert to Cosmos. Strictly after the blob write and
        # strictly best-effort — the frame is the product, this is derived from
        # it. Off the event loop because both the FLAC decode and the rolling
        # median are CPU-bound, and this handler also serves the SoH heartbeat.
        anomalies = 0
        writer = getattr(app.state, "mag_anomaly_writer", None)
        if writer is not None and writer.enabled:
            try:
                # Server-authoritative site + org, stamped the SAME way the
                # edge-detection and validator paths do, so an org-scoped admin
                # query reaches these events too. Parity-guarded vs admin.
                # `sensors:audio` FIRST: it is the only source that knows a gov
                # station's site (the static device_map has no EJ*/EP*/GW*
                # entries, so site_origin_for would return "" and org_for would
                # default it into the wrong org). Falls back to the static map
                # for phones, which ARE mapped there.
                site_label, origin = cfg.site_origin_for(sensor_id, None, None)
                site_label = (getattr(app.state, "sensor_sites", {}) or {}).get(
                    sensor_id) or site_label
                # Unresolved stays UNSTAMPED. A blank org is honest; defaulting an
                # unknown sensor into someone's org is a tenancy error that looks
                # exactly like real data.
                site_norm = (codewords.normalize_site(site_label, sensor_id, origin)
                             if site_label else "")
                docs = await asyncio.to_thread(
                    detect_and_build, body, manifest,
                    sensor_id=sensor_id, monitor_id=effective_id,
                    site_norm=site_norm,
                    org=codewords.org_for(site_norm) if site_norm else "",
                    threshold_ut=cfg.mag_anomaly_threshold_ut,
                    baseline_s=cfg.mag_anomaly_baseline_s,
                    min_event_ms=cfg.mag_anomaly_min_event_ms,
                    min_peak_ut=cfg.mag_anomaly_min_peak_ut)
                if docs:
                    anomalies = await asyncio.to_thread(writer.write, docs)
                    log.info("mag anomaly: %s -> %d event(s)", sensor_id, anomalies)
            except Exception as exc:  # noqa: BLE001 — never costs the frame
                log.warning("mag anomaly: %s failed: %s", sensor_id, exc)

        if vb is not None:
            await sink.set_key_state(vb.device_id, "verified", vb.expires_at, vb.enrolled_at)
        return {"path": blob_path, "bytes": len(body), "stored": bool(blob_path),
                "device_id": sensor_id, "monitor_id": effective_id,
                "samples": int(p.get("samples") or 0), "verified": vb is not None,
                "anomalies": anomalies}

    if enrollment is not None:

        def _jose(jws: str, code: int) -> Response:
            return Response(content=jws, media_type="application/jose", status_code=code)

        @app.post("/v1/enrollment/challenge")
        async def enrollment_challenge() -> dict:
            challenge, ttl = enrollment.issue_challenge()
            return {"challenge": challenge, "expires_in": ttl}

        @app.post("/v1/enrollment/register")
        async def enrollment_register(request: Request) -> Response:
            jws = (await request.body()).decode("ascii", "replace")
            try:
                result = enrollment.register(jws)
            except EnrollmentError as exc:
                raise HTTPException(status_code=400, detail=f"enrollment: {exc}") from exc
            code = (200 if result.status == STATUS_ACTIVE
                    else 202 if result.status == STATUS_PENDING else 403)
            return _jose(result.response_jws, code)

        @app.post("/v1/enrollment/status")
        async def enrollment_status(request: Request) -> Response:
            jws = (await request.body()).decode("ascii", "replace")
            try:
                result = enrollment.status(jws)
            except EnrollmentError as exc:
                raise HTTPException(status_code=404, detail=f"enrollment: {exc}") from exc
            return _jose(result.response_jws, 200)

        @app.post("/v1/enrollment/rotate")
        async def enrollment_rotate(request: Request) -> Response:
            jws = (await request.body()).decode("ascii", "replace")
            try:
                result = enrollment.rotate(jws)
            except EnrollmentError as exc:
                raise HTTPException(status_code=400, detail=f"rotate: {exc}") from exc
            return _jose(result.response_jws, 200)

        @app.post("/v1/device-config")
        async def device_config(request: Request) -> Response:
            jws = (await request.body()).decode("ascii", "replace")
            try:
                result = enrollment.device_config(jws)
            except EnrollmentError as exc:
                raise HTTPException(status_code=400, detail=f"config: {exc}") from exc
            return _jose(result.response_jws, 200)

    return app


def _check_auth(cfg: Config, authorization: str | None, device_id: str | None,
                signed: bool = False) -> None:
    """Per-device bearer auth. A valid token maps to an owner; unless the owner is
    the "*" gateway, the token only authorizes its own device (x-device-id must
    match), so one device's token can't be used to spoof another.

    The signed phone fleet authenticates by SIGNATURE, not a token: when `signed`
    (a JWS is present for a signature-enforced device id) the token gate is skipped
    and the burst falls through to mandatory signature verification — which is the
    real credential. A bad/absent signature for an enforced id still fails closed
    (401) downstream, so this is not a bypass."""
    if not cfg.auth_tokens:
        return  # auth disabled (dev) — no tokens configured
    if signed:
        return  # signed-fleet device: signature is the credential, enforced below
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
