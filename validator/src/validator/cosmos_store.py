"""Cosmos DB detections store — Firestore parity.

Mirrors each confirmed detection to a Cosmos container with a native TTL (the
container's default_ttl auto-expires docs ~1 h, like the GCP Firestore TTL), so
an admin UI can cheaply query recent detections. Passwordless: authenticates
with the app's managed identity via DefaultAzureCredential.

Azure SDKs are imported lazily so the validator runs locally (Cosmos disabled)
without azure-cosmos / azure-identity installed.
"""

from __future__ import annotations

import logging
import time

from .site_norm import normalize_site, org_for

log = logging.getLogger("validator.cosmos")


class CosmosDetectionStore:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.cosmos
        self._client = None
        self._container = None
        self._credential = None
        self._active = False

    async def connect(self) -> None:
        if not self._cfg.enabled or not self._cfg.endpoint:
            log.info("cosmos store disabled")
            return
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.database)
        self._container = db.get_container_client(self._cfg.container)
        self._active = True
        log.info(
            "cosmos store connected: %s/%s/%s",
            self._cfg.endpoint, self._cfg.database, self._cfg.container,
        )

    async def write(self, detection: dict, result) -> None:
        """Best-effort upsert of a confirmed detection. Never raises into the
        pipeline — a Cosmos hiccup must not drop the alert (Redis stream + TAK
        still carry it)."""
        if not self._active:
            return

        def s(k: bytes, default: str = "") -> str:
            v = detection.get(k)
            return v.decode() if isinstance(v, (bytes, bytearray)) else (v or default)

        def f(k: bytes):
            try:
                return float(s(k))
            except (TypeError, ValueError):
                return None

        origin = s(b"origin", "device")
        doc = {
            "id": s(b"detection_id"),
            "device_id": s(b"device_id"),  # partition key
            "seq": s(b"seq"),
            "origin": origin,
            "captured_ms": f(b"captured_ms"),
            # Cloud-receipt time (server clock, stamped at ingest). received_ms ->
            # confirmed_ms = skew-free in-cloud "data-detect" latency; captured_ms
            # (device clock) -> confirmed_ms = "sensor-detect" latency.
            "received_ms": f(b"received_ms"),
            # When the detection was CONFIRMED (now), not when the audio was
            # recorded. The admin derives device liveness from this — captured_ms
            # lags badly for QST/Shaw pulls (cursor minutes behind real time),
            # which made live sensors read as stale.
            "confirmed_ms": int(time.time() * 1000),
            "site": s(b"site"),
            "lat": f(b"lat"),
            "lon": f(b"lon"),
            "model_name": s(b"model_name"),
            "model_version": s(b"model_version"),
            "ae_drone_score": f(b"ae_drone_score"),
            "ae_peak": f(b"ae_peak"),
            "ae_seconds_over": f(b"ae_seconds_over"),
            "validator": getattr(result, "validator_name", "kilo"),
            # `validator_correlation` is the validator-agnostic score; `ganon_correlation`
            # is the legacy name kept for back-compat with existing records/readers.
            "ganon_correlation": result.correlation,
            "validator_correlation": result.correlation,
            "ganon_detail": result.detail,
            "confirmed": True,
            # Per-origin TTL (seconds): sim expires fast; real devices kept 30
            # days. Overrides the container default explicitly.
            "ttl": self._cfg.ttl_for(origin),
        }
        # Server-authoritative site + org (§14.7): the raw `site` is per-device and
        # inconsistent ("ARGOS - Shaw AFB / …", "Patrick (phone 3)"), so normalize it
        # the SAME way the admin does and derive the owning org, letting the admin
        # query WHERE c.org = @org server-side. Derived from device_id/site, never
        # device-sent. normalize_site/org_for are parity-guarded vs admin.
        site_norm = normalize_site(doc["site"], doc["device_id"], origin)
        doc["site_norm"] = site_norm
        doc["org"] = org_for(site_norm)
        # Structured GANON payload (prob/stage numbers, band/platform, Features
        # blob) beyond the legacy correlation + detail string. Nested under
        # `ganon`, with a few scalars promoted top-level for cheap querying.
        # Empty for non-GANON backends (Kilo/mock) => doc unchanged.
        extra = getattr(result, "extra", None) or {}
        if extra:
            doc["ganon"] = extra
            for k in ("prob_tp", "prob_tp_stage1", "prob_tp_stage2", "n_candidates",
                      "platform", "min_freq", "max_freq", "start_seconds", "end_seconds",
                      "window_start_ms"):
                v = extra.get(k)
                if v is not None:
                    doc[f"ganon_{k}"] = v
        try:
            await self._container.upsert_item(doc)
        except Exception as e:  # pragma: no cover
            log.warning("cosmos upsert failed for %s: %s", doc.get("id"), e)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()
        self._client = self._container = self._credential = None
        self._active = False
