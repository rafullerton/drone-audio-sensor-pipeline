"""Audio-archive availability across the storage tiers (Hot / Cool / Archive).

Lists the archiver's hourly FLAC blobs — ``{prefix}/{device_id}/YYYY/MM/DD/HH.flac``
— in the audio container and groups coverage by **access tier**, so an analyst
can see what's instantly readable (Hot / Cool) versus offline (Archive — needs
rehydration before it can be pulled). The three prod stages are Hot -> Cool ->
Archive; sim data sits in Cold. Each is reported independently.

azure-storage-blob is imported lazily; with no connection string set (local dev)
this returns an unconfigured result instead of erroring.
"""

from __future__ import annotations

import logging
import re

log = logging.getLogger("review.archive")

# {prefix}/{device_id}/YYYY/MM/DD/HH[.flac]  (HH may carry a -MMSS sub-hour tag in tests)
_PATH = re.compile(
    r"^(?P<prefix>[^/]+)/(?P<device>.+)/(?P<y>\d{4})/(?P<m>\d{2})/(?P<d>\d{2})/(?P<h>\d{2})(?:-\d+)?\.flac$"
)

# The stages we always surface, in lifecycle order, even when empty.
STAGES = ["Hot", "Cool", "Archive"]


class ArchiveRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._svc = None

    @property
    def configured(self) -> bool:
        return bool(self._cfg.blob_connection_string)

    async def connect(self) -> None:
        if not self.configured:
            log.info("archive availability disabled (no blob connection string)")
            return
        from azure.storage.blob.aio import BlobServiceClient

        self._svc = BlobServiceClient.from_connection_string(self._cfg.blob_connection_string)
        log.info("archive availability: container %s", self._cfg.blob_container)

    async def availability(self) -> dict:
        """Coverage grouped by tier: {tier: {blobs, bytes, devices:{dev:{hours,first,last}}}}."""
        if self._svc is None:
            return {"configured": False, "stages": STAGES, "tiers": {}}
        container = self._svc.get_container_client(self._cfg.blob_container)
        tiers: dict[str, dict] = {}
        async for blob in container.list_blobs():
            name = blob.name
            if not name.endswith(".flac"):
                continue
            m = _PATH.match(name)
            if not m:
                continue
            tier = str(getattr(blob, "blob_tier", None) or "Unknown")
            dev = m.group("device")
            hour = f"{m.group('y')}-{m.group('m')}-{m.group('d')} {m.group('h')}:00Z"
            t = tiers.setdefault(tier, {"blobs": 0, "bytes": 0, "devices": {}})
            t["blobs"] += 1
            t["bytes"] += int(blob.size or 0)
            dv = t["devices"].setdefault(dev, {"hours": 0, "first": hour, "last": hour})
            dv["hours"] += 1
            dv["first"] = min(dv["first"], hour)
            dv["last"] = max(dv["last"], hour)
        return {"configured": True, "container": self._cfg.blob_container, "stages": STAGES, "tiers": tiers}

    async def close(self) -> None:
        if self._svc is not None:
            await self._svc.close()
            self._svc = None
