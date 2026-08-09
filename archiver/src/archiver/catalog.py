"""Cosmos audio catalog — the fast "what audio exists" index.

One small doc per hourly FLAC blob (the same manifest the packager builds, plus
the blob path / size / tier / write time). This is the lookup mechanism so
availability checks never walk the blob store or rehydrate Archive:

  - "what do we have for device X in window Y?"  -> range query on this catalog
  - "is hour H online or in Archive?"            -> read `tier` (kept current by
    tools/tier_sync; `tier_at_write` preserves the at-flush value) — no blob
    call at all. Age derivation from `written_at_ms` broke in Aug 2026: the
    lifecycle's Cool->Archive leg is now 60d after last ACCESS, not blob age.

The blob store stays the source of truth for the AUDIO; this is the index for
metadata. Best-effort: a Cosmos hiccup must never drop the archive write, so
upsert failures are logged and swallowed.

Passwordless: the archiver's managed identity (DefaultAzureCredential +
AZURE_CLIENT_ID) holds account-scoped Cosmos Data Contributor. The SDK is sync
and imported lazily so the archiver runs locally (catalog disabled) without
azure-cosmos installed; the caller drives it via asyncio.to_thread.
"""

from __future__ import annotations

import logging
import time
from typing import Callable

log = logging.getLogger("archiver.catalog")


class AudioCatalog:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.catalog
        self._client = None
        self._container = None
        self._detections = None
        self._slots = None
        self._soh_history = None
        self._enrolled: set[str] = set()  # device_ids auto-enrolled this process
        self._credential = None
        self._active = False

    def connect(self) -> None:
        if not self._cfg.enabled or not self._cfg.endpoint:
            log.info("audio catalog disabled")
            return
        from azure.cosmos import CosmosClient
        from azure.identity import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.database)
        self._container = db.get_container_client(self._cfg.container)
        self._detections = db.get_container_client(self._cfg.detections_container)
        self._slots = db.get_container_client(self._cfg.slots_container)
        self._soh_history = db.get_container_client(self._cfg.soh_history_container)
        self._active = True
        log.info(
            "audio catalog connected: %s/%s/%s (detections=%s, slots=%s, enroll=%s)",
            self._cfg.endpoint, self._cfg.database, self._cfg.container,
            self._cfg.detections_container, self._cfg.slots_container,
            ",".join(sorted(self._cfg.enroll_origins)) or "off",
        )

    def read_soh_window(self, device_id: str, first_ms, last_ms) -> list[dict]:
        """Every SoH heartbeat for ``device_id`` in ``[first_ms, last_ms]`` (inclusive),
        for embedding into the hour's manifest. Single-partition range query
        (partition key = device_id), chronological, with Cosmos system fields
        (``_rid``/``_ts``/…) stripped. Best-effort: any failure returns ``[]`` — the
        SoH embed must never block the archive write."""
        if (not self._active or self._soh_history is None or not device_id
                or first_ms is None or last_ms is None):
            return []
        try:
            items = self._soh_history.query_items(
                query=("SELECT * FROM c WHERE c.device_id=@d "
                       "AND c.captured_ms>=@a AND c.captured_ms<=@b "
                       "ORDER BY c.captured_ms ASC"),
                parameters=[{"name": "@d", "value": device_id},
                            {"name": "@a", "value": first_ms},
                            {"name": "@b", "value": last_ms}],
                partition_key=device_id,
            )
            cap = self._cfg.soh_max_records
            out: list[dict] = []
            for it in items:
                out.append({k: v for k, v in it.items() if not k.startswith("_")})
                if len(out) >= cap:
                    log.warning("soh embed hit cap %d for %s [%s,%s] — truncated",
                                cap, device_id, first_ms, last_ms)
                    break
            return out
        except Exception as exc:  # noqa: BLE001 — best-effort enrichment
            log.warning("soh window read failed for %s: %s", device_id, exc)
            return []

    def enroll_token_device(self, device_id: str, origin: str, site: str = "") -> None:
        """Auto-register a token-auth feeder (gov blob) as a keyless known device
        so it shows in the admin Registered tab. Idempotent: create-if-absent,
        cached per process. Best-effort — a registry hiccup never blocks archiving.
        Token feeders have NO Barrel Proof key (`active_kid` null, `auth`=token) so
        the admin renders them distinctly from signed phones."""
        if (not self._active or self._slots is None or not device_id
                or origin not in self._cfg.enroll_origins or device_id in self._enrolled):
            return
        doc = {
            "id": device_id,
            "device_id": device_id,  # partition key
            "type": "slot",
            "auth": "token",
            "active_kid": None,
            "origin": origin,
            "site": site or "",
            "auto_enrolled": True,
            "enrolled_at": int(time.time()),
        }
        try:
            self._slots.create_item(doc)
            log.info("auto-enrolled token device %s (origin=%s, site=%s)", device_id, origin, site)
        except Exception as e:  # pragma: no cover - already-exists (409) is normal
            if "Conflict" not in type(e).__name__ and "exists" not in str(e).lower():
                log.warning("auto-enroll failed for %s: %s", device_id, e)
        self._enrolled.add(device_id)  # don't retry every hour

    def confirmed_detection_ms(self, device_id: str, lo_ms: int, hi_ms: int) -> list[int]:
        """captured_ms of CONFIRMED drone detections for a device in [lo, hi]
        (single-partition on /device_id; excludes the voice audit). Used to decide
        whether to keep a voice-tagged burst at archive time. Best-effort: on any
        error returns [] (which, for a voice burst, means strip — fail-closed/PII-safe)."""
        if not self._active or self._detections is None:
            return []
        query = (
            "SELECT c.captured_ms FROM c WHERE c.device_id=@d AND c.confirmed=true "
            "AND c.captured_ms>=@lo AND c.captured_ms<=@hi "
            "AND (NOT IS_DEFINED(c.kind) OR c.kind!='voice')"
        )
        params = [{"name": "@d", "value": device_id},
                  {"name": "@lo", "value": lo_ms}, {"name": "@hi", "value": hi_ms}]
        try:
            return [int(r["captured_ms"]) for r in self._detections.query_items(
                query=query, parameters=params, partition_key=device_id)
                if r.get("captured_ms") is not None]
        except Exception as e:  # noqa: BLE001
            log.warning("detections lookup failed for %s: %s", device_id, e)
            return []

    def upsert(self, manifest: dict, *, blob_path: str, origin: str,
               flac_tier: str, size_bytes: int,
               catalog_id_path: str | None = None,
               is_current: Callable[[], bool] | None = None) -> None:
        """Index one committed hourly generation.

        ``blob_path`` is the immutable revision to download. ``catalog_id_path``
        is the stable logical ``.../<hour>.flac`` identity, so reopening an hour
        replaces its one Cosmos row rather than leaking one row per revision.
        ``is_current`` is the manifest-pointer fence used by the live archiver.
        With it, the read/check/conditional-replace loop prevents a callback that
        lost its Blob lease from regressing a newer catalog row. Legacy callers
        may omit both, retaining the prior best-effort unconditional upsert.
        """
        if not self._active:
            return
        now_ms = int(time.time() * 1000)
        # hour = "YYYY/MM/DD/HH" -> a sortable hour key for range queries.
        hour = manifest.get("hour", "")
        # Cosmos doc ids may not contain / \ ? #. Keep the actual immutable path
        # as a field, but derive the id from the stable logical hour path.
        identity = catalog_id_path or blob_path
        doc_id = identity.translate({ord(c): "_" for c in "/\\?#"})
        doc = {
            "id": doc_id,                          # safe id; blob_path kept below
            "device_id": manifest.get("device_id"),  # partition key
            "origin": origin,
            "site": manifest.get("site"),
            "hour": hour,
            "hour_key": hour.replace("/", ""),     # "YYYYMMDDHH" for BETWEEN queries
            "blob_path": blob_path,
            "catalog_id_path": identity,
            "archive_transaction_id": (
                (manifest.get("_archive_commit") or {}).get("transaction_id")
            ),
            "size_bytes": size_bytes,
            "sample_rate": manifest.get("sample_rate"),
            "duration_s": manifest.get("duration_s"),
            "burst_count": manifest.get("burst_count"),
            "first_captured_ms": manifest.get("first_captured_ms"),
            "last_captured_ms": manifest.get("last_captured_ms"),
            # Availability oracle: tier the blob was written at + when it was
            # written. Current tier is a pure function of (written_at_ms, policy);
            # consumers derive Hot/Cool/Archive without a blob call. An optional
            # Event-Grid BlobTierChanged sync can overwrite `tier` for exactness.
            "tier_at_write": flac_tier,
            "tier": flac_tier,
            "written_at_ms": now_ms,
        }
        # sim docs self-expire with their blobs (~48h); prod docs persist.
        if origin == "sim" and self._cfg.sim_ttl_seconds > 0:
            doc["ttl"] = self._cfg.sim_ttl_seconds
        try:
            if is_current is None:
                self._container.upsert_item(doc)
                return

            from azure.core import MatchConditions
            from azure.cosmos.exceptions import (
                CosmosAccessConditionFailedError,
                CosmosResourceExistsError,
                CosmosResourceNotFoundError,
            )

            for _ in range(5):
                try:
                    previous = self._container.read_item(
                        item=doc_id, partition_key=doc["device_id"]
                    )
                except CosmosResourceNotFoundError:
                    previous = None

                # Check the authoritative stable manifest only after capturing the
                # catalog ETag. If a newer callback wins between this check and the
                # write, our conditional create/replace fails and the loop rechecks.
                if not is_current():
                    log.info("skipping superseded catalog generation %s", blob_path)
                    return
                try:
                    if previous is None:
                        self._container.create_item(doc)
                    else:
                        previous_etag = previous.get("_etag")
                        if not previous_etag:
                            raise RuntimeError("catalog read returned no ETag")
                        self._container.replace_item(
                            item=previous,
                            body=doc,
                            etag=previous_etag,
                            match_condition=MatchConditions.IfNotModified,
                        )
                    return
                except (CosmosResourceExistsError, CosmosAccessConditionFailedError):
                    continue
            log.warning("catalog CAS remained contended for %s", blob_path)
        except Exception as e:  # pragma: no cover - best effort
            log.warning("catalog upsert failed for %s: %s", blob_path, e)

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
        self._client = self._container = self._detections = self._credential = None
        self._active = False
