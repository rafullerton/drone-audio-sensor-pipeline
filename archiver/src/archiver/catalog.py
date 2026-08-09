"""Cosmos audio catalog — the fast "what audio exists" index.

One small doc per hourly FLAC blob (the same manifest the packager builds, plus
the blob path / size / tier / write time). This is the lookup mechanism so
availability checks never walk the blob store or rehydrate Archive:

  - "what do we have for device X in window Y?"  -> range query on this catalog
  - "is hour H online or in Archive?"            -> read `tier` (kept current by
    tools/tier_sync; `tier_at_write` preserves the at-flush value) — no blob
    call at all. Age derivation from `written_at_ms` broke in Aug 2026: the
    lifecycle's Cool->Archive leg is now 60d after last ACCESS, not blob age.

The blob store stays the source of truth for the AUDIO; Cosmos remains the
authoritative discovery index.  Stream callers may still opt into legacy
best-effort behavior explicitly, but schema-v2 publication and the active Blob
Finalizer use ``strict=True``: a Cosmos failure propagates, leaves the durable
source/outbox recoverable, and prevents source completion, cleanup, and ACK.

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


class CatalogCommitError(RuntimeError):
    """The canonical archive's required Cosmos index did not commit."""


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

    def read_soh_window(
        self, device_id: str, first_ms, last_ms, *, strict: bool = False
    ) -> list[dict]:
        """Every SoH heartbeat for ``device_id`` in ``[first_ms, last_ms]`` (inclusive),
        for embedding into the hour's manifest. Single-partition range query
        (partition key = device_id), chronological, with Cosmos system fields
        (``_rid``/``_ts``/…) stripped. Best-effort: any failure returns ``[]`` — the
        SoH embed must never block the archive write."""
        if not device_id or first_ms is None or last_ms is None:
            return []
        if not self._active or self._soh_history is None:
            if strict:
                raise CatalogCommitError("SOH history catalog is not connected")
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
        except Exception as exc:  # noqa: BLE001 — best-effort unless strict
            if strict:
                raise CatalogCommitError(
                    f"soh window read failed for {device_id}: {exc}"
                ) from exc
            log.warning("soh window read failed for %s: %s", device_id, exc)
            return []

    def read_archive_entry(
        self,
        device_id: str,
        catalog_id_path: str,
        *,
        strict: bool = False,
    ) -> dict | None:
        """Read one stable ``audio_catalog`` row by its logical Blob identity.

        Cleanup verification uses this as a fail-closed secondary-index fence:
        the row must still identify the same *current* manifest transaction and
        immutable FLAC revision that were read from Blob.  The Cosmos ``_etag``
        is intentionally retained so a caller can prove the row stayed stable
        across a longer source-verification pass.
        """

        if not device_id or not catalog_id_path:
            if strict:
                raise CatalogCommitError(
                    "audio catalog read requires device_id and catalog_id_path"
                )
            return None
        if not self._active or self._container is None:
            if strict:
                raise CatalogCommitError("audio catalog is not connected")
            return None
        doc_id = catalog_id_path.translate({ord(c): "_" for c in "/\\?#"})
        try:
            item = self._container.read_item(
                item=doc_id,
                partition_key=device_id,
            )
            return dict(item)
        except Exception as exc:  # noqa: BLE001 -- SDK boundary
            if strict:
                raise CatalogCommitError(
                    f"audio catalog read failed for {catalog_id_path}: {exc}"
                ) from exc
            log.warning("audio catalog read failed for %s: %s", catalog_id_path, exc)
            return None

    def read_soh_history_record(
        self,
        device_id: str,
        record_id: str,
        *,
        strict: bool = False,
    ) -> dict | None:
        """Read one exact SoH history record, preserving its Cosmos ``_etag``."""

        if not device_id or not record_id:
            if strict:
                raise CatalogCommitError(
                    "SOH history read requires device_id and record_id"
                )
            return None
        if not self._active or self._soh_history is None:
            if strict:
                raise CatalogCommitError("SOH history catalog is not connected")
            return None
        try:
            item = self._soh_history.read_item(
                item=record_id,
                partition_key=device_id,
            )
            return dict(item)
        except Exception as exc:  # noqa: BLE001 -- SDK boundary
            if strict:
                raise CatalogCommitError(
                    f"SOH history read failed for {record_id}: {exc}"
                ) from exc
            log.warning("SOH history read failed for %s: %s", record_id, exc)
            return None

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

    def partition_keys_for_hour(
        self,
        device_id: str,
        clock_hour_key: str,
        *,
        origin: str,
        strict: bool = False,
    ) -> tuple[str, ...]:
        """Return current canonical keys for one device and UTC clock hour.

        Historical OWA data straddles an hourly-to-15-minute layout change.  The
        stable ``audio_catalog`` rows are the authoritative discovery contract,
        so migration/backfill code asks the catalog which key family already
        exists instead of probing Blob names or assuming today's window.  An
        empty tuple means a true catalog hole; callers may apply only an
        explicitly configured fallback in that case.
        """
        if not device_id or not clock_hour_key or not origin:
            if strict:
                raise CatalogCommitError(
                    "partition lookup requires origin, device, and hour"
                )
            return ()
        if not self._active or self._container is None:
            if strict:
                raise CatalogCommitError("audio catalog is not connected")
            return ()
        query = (
            "SELECT VALUE c.hour FROM c WHERE c.origin=@origin AND "
            "(c.hour=@hour OR STARTSWITH(c.hour, @quarter_prefix))"
        )
        parameters = [
            {"name": "@origin", "value": origin},
            {"name": "@hour", "value": clock_hour_key},
            {"name": "@quarter_prefix", "value": f"{clock_hour_key}-"},
        ]
        try:
            values = self._container.query_items(
                query=query,
                parameters=parameters,
                partition_key=device_id,
            )
            return tuple(sorted({str(value) for value in values if value}))
        except Exception as exc:  # noqa: BLE001 -- strict at finalizer boundary
            if strict:
                raise CatalogCommitError(
                    f"archive partition lookup failed for "
                    f"{origin}/{device_id}/{clock_hour_key}: {exc}"
                ) from exc
            log.warning(
                "archive partition lookup failed for %s/%s/%s: %s",
                origin,
                device_id,
                clock_hour_key,
                exc,
            )
            return ()

    def upsert(self, manifest: dict, *, blob_path: str, origin: str,
               flac_tier: str, size_bytes: int,
               catalog_id_path: str | None = None,
               is_current: Callable[[], bool] | None = None,
               strict: bool = False) -> bool:
        """Index one committed hourly generation.

        ``blob_path`` is the immutable revision to download. ``catalog_id_path``
        is the stable logical ``.../<hour>.flac`` identity, so reopening an hour
        replaces its one Cosmos row rather than leaking one row per revision.
        ``is_current`` is the manifest-pointer fence used by the live archiver.
        With it, the read/check/conditional-replace loop prevents a callback that
        lost its Blob lease from regressing a newer catalog row. Legacy callers
        may omit both only when they intentionally accept best-effort indexing.
        """
        if not self._active:
            if strict:
                raise CatalogCommitError("audio catalog is not connected")
            return False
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
                return True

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
                    if strict:
                        raise CatalogCommitError(
                            f"manifest generation was superseded before catalog commit: {blob_path}"
                        )
                    return False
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
                    return True
                except (CosmosResourceExistsError, CosmosAccessConditionFailedError):
                    continue
            message = f"catalog CAS remained contended for {blob_path}"
            if strict:
                raise CatalogCommitError(message)
            log.warning(message)
            return False
        except CatalogCommitError:
            raise
        except Exception as e:  # pragma: no cover - best effort unless strict
            if strict:
                raise CatalogCommitError(
                    f"catalog upsert failed for {blob_path}: {e}"
                ) from e
            log.warning("catalog upsert failed for %s: %s", blob_path, e)
            return False

    def write_soh_history(
        self, device_id: str, soh: dict, *, strict: bool = False
    ) -> str | None:
        """Idempotently persist the exact SoH record embedded in a manifest.

        The document identity/partition contract matches ``ingest.SohHistoryWriter``.
        Stream ingestion remains best-effort; the Blob Finalizer uses ``strict``
        because a queue job cannot be complete while its durable SoH is missing.
        """
        captured_ms = soh.get("captured_ms") if isinstance(soh, dict) else None
        if not device_id or not isinstance(captured_ms, int):
            if strict:
                raise CatalogCommitError("SOH history requires device_id and captured_ms")
            return None
        if not self._active or self._soh_history is None:
            if strict:
                raise CatalogCommitError("SOH history catalog is not connected")
            return None
        document_id = f"{device_id}:{captured_ms}"
        doc = {**soh, "id": document_id, "device_id": device_id}
        try:
            self._soh_history.upsert_item(doc)
            return document_id
        except Exception as exc:  # pragma: no cover - SDK boundary
            if strict:
                raise CatalogCommitError(
                    f"SOH history write failed for {device_id}: {exc}"
                ) from exc
            log.warning("soh history write failed for %s: %s", device_id, exc)
            return None

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
        self._client = self._container = self._detections = self._slots = None
        self._soh_history = self._credential = None
        self._active = False
