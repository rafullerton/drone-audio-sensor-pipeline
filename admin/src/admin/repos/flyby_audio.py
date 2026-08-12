"""Audio for a flyby — the sensor recordings that overlap the flight, for the
Flyby Review page's "known sensors" list and its "download the data" button.

A flyby's sensors are the ``audio_catalog`` device-hours whose ``site`` matches the
flyby's site and whose capture window overlaps the flight. The hourly FLAC lives in
the archiver's blob container (``prod/<device>/<YYYY>/<MM>/<DD>/<HH>.flac``); over
time the lifecycle tiers it to Archive.

Download honors that lifecycle: if a blob is Archived it can't be read directly, so
we kick a **High-priority rehydrate** and tell the caller it'll take a bit. The
caller keeps the page open and polls; the moment a blob is online the browser hits
the download route, which does a **Get Blob read** — that both serves the bytes and
resets the last-access clock, so the audio-archive lifecycle (@60d since last read)
won't immediately re-archive it. Best-effort throughout: no blob config -> disabled.
"""

from __future__ import annotations

import logging

log = logging.getLogger("admin.flyby_audio")

AUDIO_PREFIX = "prod/"   # the only blobs the download route will read


def _site_query_value(flyby: dict) -> str | None:
    """The audio_catalog `site` to match. Flybys labelled by bare coords (the
    north-site flight) have no site name to join on -> None (no linked audio)."""
    site = (flyby.get("site") or "").strip()
    if not site or ("," in site and any(ch.isdigit() for ch in site)):
        return None
    return site


class FlybyAudioRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._cosmos = None
        self._credential = None
        self._catalog = None
        self._soh = None
        self._blobsvc = None
        self._container = None

    @property
    def configured(self) -> bool:
        return self._catalog is not None and self._container is not None

    async def connect(self) -> None:
        # audio_catalog (device-hour -> blob_path + tier), same Cosmos as detections.
        try:
            from azure.cosmos.aio import CosmosClient
            from azure.identity.aio import DefaultAzureCredential
            if self._cfg.cosmos_endpoint:
                self._credential = DefaultAzureCredential()
                self._cosmos = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
                db = self._cosmos.get_database_client(self._cfg.cosmos_database)
                self._catalog = db.get_container_client("audio_catalog")
                self._soh = db.get_container_client("soh_history")
        except Exception as e:  # noqa: BLE001 — feature degrades to "no audio"
            log.warning("flyby_audio catalog unavailable: %s", e)
        # blob (reuse the Replay tab's connection string / account).
        try:
            conn = self._cfg.replay_blob_connection_string
            acct = self._cfg.replay_blob_account_url
            from azure.storage.blob.aio import BlobServiceClient
            if conn:
                self._blobsvc = BlobServiceClient.from_connection_string(conn)
            elif acct:
                from azure.identity.aio import DefaultAzureCredential
                self._credential = self._credential or DefaultAzureCredential()
                self._blobsvc = BlobServiceClient(acct, credential=self._credential)
            if self._blobsvc is not None:
                self._container = self._blobsvc.get_container_client(self._cfg.replay_blob_container)
            log.info("flyby_audio: catalog=%s blob=%s", bool(self._catalog), bool(self._container))
        except Exception as e:  # noqa: BLE001
            log.warning("flyby_audio blob unavailable: %s", e)

    def blob_name(self, blob_path: str) -> str:
        """Catalog stores the container-qualified path (``audio/prod/…``); the blob
        client wants the name RELATIVE to the container (``prod/…``).

        Public because the Availability audio export reads the same archive through
        this repo — the blob plumbing here (live tier, High-priority rehydrate,
        last-access-resetting reads, FLAC→WAV) is not flyby-specific.
        """
        pfx = f"{self._cfg.replay_blob_container}/"
        return blob_path[len(pfx):] if blob_path.startswith(pfx) else blob_path

    # Back-compat alias for the flyby call sites.
    _blob_name = blob_name

    async def tier_of(self, blob_path: str) -> tuple[str | None, str | None, bool]:
        """``(tier, archive_status, exists)`` for a catalog ``blob_path``."""
        return await self._live_tier(self.blob_name(blob_path))

    async def start_rehydrate(self, blob_path: str) -> bool:
        """Kick a High-priority rehydrate on an Archived blob. Archive-tier blobs
        cannot be read at all, so an export that touches one has to start this and
        tell the caller to come back."""
        if self._container is None:
            return False
        try:
            from azure.storage.blob import StandardBlobTier
            await self._container.get_blob_client(
                self.blob_name(blob_path)).set_standard_blob_tier(
                    StandardBlobTier.HOT, rehydrate_priority="High")
            log.info("audio export: High-priority rehydrate kicked for %s", blob_path)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("audio export rehydrate %s failed: %s", blob_path, e)
            return False

    async def _catalog_rows(self, flyby: dict) -> list[dict]:
        """audio_catalog device-hours for this flyby (site match + time overlap)."""
        site = _site_query_value(flyby)
        if self._catalog is None or site is None:
            return []
        q = ("SELECT c.device_id, c.site, c.hour_key, c.blob_path, c.tier, c.size_bytes, "
             "c.first_captured_ms, c.last_captured_ms FROM c "
             "WHERE c.site=@site AND c.first_captured_ms<=@e AND c.last_captured_ms>=@s")
        params = [{"name": "@site", "value": site},
                  {"name": "@s", "value": int(flyby["start_ms"])},
                  {"name": "@e", "value": int(flyby["end_ms"])}]
        out = []
        try:
            async for r in self._catalog.query_items(query=q, parameters=params):
                if r.get("blob_path"):
                    out.append(r)
        except Exception as e:  # noqa: BLE001
            log.warning("flyby_audio catalog query failed: %s", e)
        return out

    async def sensors_for(self, flyby: dict) -> list[dict]:
        """Distinct sensors that recorded during the flyby (the 'known sensors')."""
        by: dict[str, dict] = {}
        for r in await self._catalog_rows(flyby):
            d = r["device_id"]
            s = by.setdefault(d, {"device_id": d, "hours": 0, "bytes": 0})
            s["hours"] += 1
            s["bytes"] += int(r.get("size_bytes") or 0)
        return sorted(by.values(), key=lambda x: x["device_id"])

    async def sensor_tracks(self, devices: list[str], start_ms: int, end_ms: int) -> dict[str, list]:
        """Per-device SOH position track over the flyby window (sensors MOVE — R&D
        phones). soh_history carries lat/lon per heartbeat (~1/min). Returns
        {device: [[t_ms, lat, lon], …]} sorted by time; a ±2 min pad ensures a point
        at each edge for interpolation. Empty for a device with no positioned SOH."""
        out: dict[str, list] = {}
        if self._soh is None:
            return out
        pad = 120000
        q = ("SELECT c.latitude, c.longitude, c.captured_ms FROM c WHERE c.device_id=@d "
             "AND IS_DEFINED(c.latitude) AND c.captured_ms>=@s AND c.captured_ms<=@e "
             "ORDER BY c.captured_ms")
        for dev in devices:
            params = [{"name": "@d", "value": dev},
                      {"name": "@s", "value": int(start_ms) - pad},
                      {"name": "@e", "value": int(end_ms) + pad}]
            pts = []
            try:
                async for r in self._soh.query_items(query=q, parameters=params):
                    la, lo = r.get("latitude"), r.get("longitude")
                    if isinstance(la, (int, float)) and isinstance(lo, (int, float)) and (la or lo):
                        pts.append([r.get("captured_ms"), round(la, 6), round(lo, 6)])
            except Exception as e:  # noqa: BLE001
                log.warning("flyby_audio soh track %s failed: %s", dev, e)
            if pts:
                out[dev] = pts
        return out

    async def _live_tier(self, name: str) -> tuple[str | None, str | None, bool]:
        """(blob_tier, archive_status, exists) read live — archive_status is set
        while a rehydrate is pending. Readable without rehydration. tier is None for
        an inferred-default (Hot) blob, so callers key off Archive, not None."""
        try:
            props = await self._container.get_blob_client(name).get_blob_properties()
            bt = getattr(props, "blob_tier", None)
            return (str(bt) if bt else None, getattr(props, "archive_status", None), True)
        except Exception as e:  # noqa: BLE001 — BlobNotFound etc.
            log.warning("flyby_audio props %s: %s", name, e)
            return (None, None, False)

    async def prepare(self, flyby: dict) -> dict:
        """List the flyby's audio blobs with LIVE tier; kick a High-priority
        rehydrate on any that are Archived. Returns per-file status."""
        rows = await self._catalog_rows(flyby)
        files, archived, rehydrating, ready, missing = [], 0, 0, 0, 0
        for r in rows:
            name = self._blob_name(r["blob_path"])
            tier, arch, exists = await self._live_tier(name)
            is_arch = (tier or "").lower() == "archive"
            is_rehy = bool(arch) and "rehydrate" in str(arch).lower()
            if exists and is_arch and not is_rehy and self._container is not None:
                try:
                    from azure.storage.blob import StandardBlobTier
                    await self._container.get_blob_client(name).set_standard_blob_tier(
                        StandardBlobTier.HOT, rehydrate_priority="High")
                    is_rehy = True
                    log.info("flyby_audio: High-priority rehydrate kicked for %s", name)
                except Exception as e:  # noqa: BLE001
                    log.warning("flyby_audio rehydrate %s failed: %s", name, e)
            online = exists and not is_arch and not is_rehy
            archived += 1 if is_arch else 0
            rehydrating += 1 if is_rehy else 0
            ready += 1 if online else 0
            missing += 0 if exists else 1
            files.append({"device_id": r["device_id"], "hour_key": r.get("hour_key"),
                          "path": name, "tier": tier or ("Hot" if exists else None),
                          "size_bytes": r.get("size_bytes"), "exists": exists,
                          "archived": is_arch, "rehydrating": is_rehy, "ready": online})
        files.sort(key=lambda f: (f["device_id"], f["hour_key"] or ""))
        return {"available": self.configured, "files": files, "count": len(files),
                "ready": ready, "rehydrating": rehydrating, "archived": archived, "missing": missing}

    async def blob_ready(self, path: str) -> bool:
        tier, arch, exists = await self._live_tier(self._blob_name(path))
        return exists and (tier or "").lower() != "archive" and not arch

    async def read_blob(self, path: str) -> bytes | None:
        """Get Blob (serves bytes AND resets the last-access clock -> beats the
        re-archive race). None if still archived / unavailable."""
        if self._container is None or not path.startswith(AUDIO_PREFIX):
            return None
        try:
            stream = await self._container.get_blob_client(path).download_blob()
            return await stream.readall()
        except Exception as e:  # noqa: BLE001
            log.warning("flyby_audio read %s failed: %s", path, e)
            return None

    async def read_audio(self, path: str, fmt: str = "wav") -> tuple[bytes, str, str] | None:
        """Read a blob and return (bytes, content_type, ext) in the requested format.
        Blobs are stored FLAC; WAV (the friendlier default) is transcoded via
        libsndfile off the event loop. Falls back to FLAC if transcode fails."""
        import asyncio
        raw = await self.read_blob(path)
        if raw is None:
            return None
        if (fmt or "wav").lower() == "flac":
            return raw, "audio/flac", "flac"

        def _to_wav(b: bytes) -> bytes:
            import io
            import soundfile as sf
            data, sr = sf.read(io.BytesIO(b), dtype="int16", always_2d=False)
            out = io.BytesIO()
            sf.write(out, data, sr, format="WAV", subtype="PCM_16")
            return out.getvalue()

        try:
            return await asyncio.to_thread(_to_wav, raw), "audio/wav", "wav"
        except Exception as e:  # noqa: BLE001 — serve the FLAC rather than fail the download
            log.warning("flyby_audio flac->wav %s failed: %s; serving flac", path, e)
            return raw, "audio/flac", "flac"

    async def close(self) -> None:
        for c in (self._blobsvc, self._cosmos, self._credential):
            try:
                if c is not None:
                    await c.close()
            except Exception:  # noqa: BLE001
                pass
