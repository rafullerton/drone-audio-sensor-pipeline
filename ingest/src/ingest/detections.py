"""Edge-detection intake — the Stillhouse `/v1/detections` sink.

A Stillhouse phone runs the detector on-device and posts a signed decision here;
the cloud does NOT re-run the cascade. Each message is:
  * written to the **`detections` Redis stream** (schema-compatible with the
    validator's output) so `tak_publisher` disseminates it as CoT, and
  * mirrored **best-effort to Cosmos `detections`** so the admin dashboard shows
    it — the one row per event evolves as the event progresses.

Three message kinds (see stillhouse EventMessage):
  * `detection`   — first fire: new stream entry (fires TAK) + new Cosmos doc.
  * `still_active`— every ~30 s while the drone persists: a fresh stream entry
    (keeps the CoT marker from going stale on a long event) + Cosmos upsert that
    refreshes the SAME event doc (`confirmed_ms`, peak correlation, still active).
  * `cleared`     — 60 s of silence: Cosmos upsert marking the event ended; no new
    TAK (the last marker ages out by its stale time).

Cosmos doc id = the `event_id`, so `detection`/`still_active`/`cleared` upsert one
evolving row per event (not three); the stream `detection_id` is unique per
message so TAK sees each. Cosmos is best-effort (a hiccup never fails the 202 —
the stream + TAK still carry it), sync SDK run via asyncio.to_thread like
soh_history.
"""

from __future__ import annotations

import logging
import time

from .codewords import normalize_site, org_for

log = logging.getLogger("ingest.detections")

# Kinds that produce a `detections`-stream entry (i.e. reach TAK). `cleared` is
# Cosmos-only — it closes the admin row without emitting another CoT marker.
_STREAM_KINDS = {"detection", "still_active"}


class DetectionWriter:
    """Writes edge detections to the detections stream + (optional) Cosmos."""

    def __init__(self, sink, cfg, container=None) -> None:
        self._sink = sink
        self._cfg = cfg
        self._container = container  # azure.cosmos ContainerProxy or None

    async def publish(self, *, device_id: str, payload: dict, verified: bool) -> str | None:
        """Route one verified detection message. `payload` is the signed manifest
        (kind/event_id/correlation/... + optional latitude/longitude). Returns the
        stream entry id (str) when one was written, else None."""
        kind = str(payload.get("kind", "detection"))
        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            log.warning("detection from %s missing event_id; dropping", device_id)
            return None

        now_ms = int(time.time() * 1000)
        captured_ms = int(payload.get("captured_ms") or payload.get("last_detection_ms") or now_ms)
        corr = _f(payload.get("correlation") or payload.get("peak_correlation"))
        prob = _f(payload.get("prob_tp"))
        lat = _f(payload.get("latitude"))
        lon = _f(payload.get("longitude"))
        # Site is server-authoritative (derived from the device-id codeword) — the
        # phone doesn't send it. Reuse the same mapping the burst path uses.
        site_label, origin = self._cfg.site_origin_for(device_id, None, None)

        stream_id = None
        if kind in _STREAM_KINDS:
            detection_id = f"{event_id}:{kind}:{captured_ms}"
            fields = {
                b"detection_id": detection_id.encode(),
                b"device_id": device_id.encode(),
                b"seq": b"0",
                b"captured_ms": str(captured_ms).encode(),
                b"received_ms": str(now_ms).encode(),
                b"site": site_label.encode(),
                b"lat": (repr(lat) if lat is not None else "").encode(),
                b"lon": (repr(lon) if lon is not None else "").encode(),
                b"model_name": self._cfg.edge_detection_model.encode(),
                b"model_version": str(payload.get("validator") or self._cfg.edge_validator_name).encode(),
                b"validator": str(payload.get("validator") or self._cfg.edge_validator_name).encode(),
                b"ganon_correlation": (repr(corr) if corr is not None else "").encode(),
                b"ganon_detail": f"edge:{kind}:prob_tp={prob}".encode(),
                b"confirmed": b"1",
                b"confirmed_ms": str(now_ms).encode(),
                # Edge-specific extras (admin can group a track by event_id).
                b"event_id": event_id.encode(),
                b"kind": kind.encode(),
                b"origin": (origin or "device").encode(),
                b"signature_verified": (b"1" if verified else b"0"),
            }
            stream_id = (await self._sink.publish_detection(fields)).decode()

        # Cosmos upsert — one evolving doc per event (id = event_id).
        if self._container is not None:
            doc = {
                "id": event_id,               # one row per event
                "device_id": device_id,       # partition key
                "event_id": event_id,
                "kind": kind,
                "origin": origin,
                "site": site_label,
                "captured_ms": captured_ms,
                "received_ms": now_ms,
                "confirmed_ms": now_ms,
                "lat": lat, "lon": lon,
                "model_name": self._cfg.edge_detection_model,
                "model_version": str(payload.get("validator") or self._cfg.edge_validator_name),
                "validator": str(payload.get("validator") or self._cfg.edge_validator_name),
                "ganon_correlation": corr,
                "ganon_detail": f"edge:{kind}:prob_tp={prob}",
                "confirmed": True,
                "ended": kind == "cleared",
                "first_detection_ms": payload.get("first_detection_ms"),
                "last_detection_ms": payload.get("last_detection_ms"),
                "duration_s": payload.get("duration_s"),
                "signature_verified": verified,
                "ttl": self._cfg.edge_detection_ttl_s,
            }
            # Server-authoritative site + org (§14.7), same fields the validator
            # (Phantom) path stamps so the admin can query WHERE c.org = @org
            # server-side. site_label is already codeword-derived; normalize it the
            # SAME way the admin does (idempotent for clean phone sites) and derive
            # the owning org. normalize_site/org_for are parity-guarded vs admin.
            site_norm = normalize_site(site_label, device_id, origin)
            doc["site_norm"] = site_norm
            doc["org"] = org_for(site_norm)
            import asyncio
            await asyncio.to_thread(self._upsert, doc)

        log.info("edge detection %s kind=%s device=%s site=%s corr=%s (stream=%s)",
                 event_id, kind, device_id, site_label, corr, stream_id)
        return stream_id

    def _upsert(self, doc: dict) -> None:
        try:
            self._container.upsert_item(doc)
        except Exception as exc:  # noqa: BLE001 — Cosmos mirror is best-effort
            log.warning("detection cosmos upsert failed for %s: %s", doc.get("id"), exc)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
