"""Azure Blob writer.

Blob layout (under the container, default ``audio``):

    <prefix>/<device_id>/<YYYY>/<MM>/<DD>/<HH>.flac            (FLAC audio)
    <manifest_prefix>/<prefix>/<device_id>/<YYYY>/.../<HH>.manifest.json

``prefix`` is ``sim`` or ``prod`` by burst origin; the Terraform lifecycle rules
match on ``<container>/sim/`` and ``<container>/prod/`` to age the AUDIO. The
manifest is written under a SEPARATE ``manifest_prefix`` (default ``manifests``)
so the audio's archive lifecycle never tiers it — per-hour metadata stays online
(Cool) and is readable without rehydrating the FLAC.

Each FLAC also gets blob **index tags** (origin/device/site/day) so
``Find Blobs by Tags`` answers "what audio exists" across any tier — including
Archive — with no rehydration, as a native fallback to the Cosmos catalog.

Auth: a connection string (Azurite or account key) if provided, otherwise an
account URL + DefaultAzureCredential (managed identity in Azure).
"""

from __future__ import annotations

import json
import logging
import re

from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import BlobServiceClient, StandardBlobTier

log = logging.getLogger("archiver.blobstore")

_TIERS = {
    "hot": StandardBlobTier.HOT,
    "cool": StandardBlobTier.COOL,
    "cold": StandardBlobTier.COLD,
    "archive": StandardBlobTier.ARCHIVE,
}

# Azure blob index tag values allow only [A-Za-z0-9 +-./:=_] (<=256 chars).
# Site labels are free-form ("East of main house / Tunnel link", "(phone 3)"),
# so sanitize before tagging — an invalid tag fails the whole upload.
_TAG_DISALLOWED = re.compile(r"[^A-Za-z0-9 +\-./:=_]")


def _tag_value(v: str) -> str:
    return _TAG_DISALLOWED.sub("_", str(v))[:256]


class BlobStore:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.blob
        self._svc: BlobServiceClient | None = None

    def connect(self) -> None:
        if self._cfg.connection_string:
            self._svc = BlobServiceClient.from_connection_string(self._cfg.connection_string)
        elif self._cfg.account_url:
            from azure.identity import DefaultAzureCredential

            self._svc = BlobServiceClient(
                self._cfg.account_url, credential=DefaultAzureCredential()
            )
        else:
            raise ValueError(
                "set ARCHIVER_BLOB_CONNECTION_STRING or ARCHIVER_BLOB_ACCOUNT_URL"
            )
        container = self._svc.get_container_client(self._cfg.container)
        try:
            container.create_container()
            log.info("created container %s", self._cfg.container)
        except Exception:  # already exists -> fine
            pass
        log.info("blob store connected: container=%s", self._cfg.container)

    def prefix_for(self, origin: str) -> str:
        return self._cfg.sim_prefix if origin == "sim" else self._cfg.prod_prefix

    def upload_tier_for(self, origin: str) -> str:
        return self._cfg.sim_upload_tier if origin == "sim" else self._cfg.prod_upload_tier

    def write_hour(
        self, *, origin: str, device_id: str, hour_key: str, flac: bytes,
        manifest: bytes, site: str | None = None
    ) -> str:
        assert self._svc is not None, "connect() first"
        prefix = self.prefix_for(origin)
        base = f"{prefix}/{device_id}/{hour_key}"
        flac_tier = _TIERS.get(self.upload_tier_for(origin).lower())
        manifest_tier = _TIERS.get(self._cfg.manifest_tier.lower())
        container = self._svc.get_container_client(self._cfg.container)

        # Index tags: queryable across tiers (incl. Archive) with no rehydration.
        # hour_key is YYYY/MM/DD/HH -> day = first 10 chars. Values sanitized to
        # the blob-tag charset so a free-form site label can't fail the upload.
        tags = {
            "origin": _tag_value(origin),
            "device": _tag_value(device_id),
            "day": _tag_value(hour_key[:10]),
        }
        if site:
            tags["site"] = _tag_value(site)
        container.upload_blob(
            name=f"{base}.flac", data=flac, overwrite=True,
            standard_blob_tier=flac_tier, tags=tags,
        )
        # Manifest under the separate prefix at a never-archived tier.
        container.upload_blob(
            name=f"{self._cfg.manifest_prefix}/{base}.manifest.json", data=manifest,
            overwrite=True, standard_blob_tier=manifest_tier,
        )
        log.info(
            "wrote %s.flac (%d bytes, tier=%s) + manifest (tier=%s)",
            base, len(flac),
            flac_tier.value if flac_tier else "default",
            manifest_tier.value if manifest_tier else "default",
        )
        return f"{self._cfg.container}/{base}.flac"

    def read_hour(
        self, *, origin: str, device_id: str, hour_key: str
    ) -> tuple[bytes, dict] | None:
        """Return the (flac, manifest) already archived for this (origin, device,
        hour), or None if none exists. Used by _flush to MERGE a re-flush (late
        bursts / backfill / restart) into the existing hour instead of clobbering
        it with overwrite=True — the flush-overwrite data-loss bug."""
        assert self._svc is not None, "connect() first"
        base = f"{self.prefix_for(origin)}/{device_id}/{hour_key}"
        container = self._svc.get_container_client(self._cfg.container)
        try:
            flac = container.download_blob(f"{base}.flac").readall()
        except ResourceNotFoundError:
            return None
        manifest: dict = {}
        try:
            mbytes = container.download_blob(
                f"{self._cfg.manifest_prefix}/{base}.manifest.json"
            ).readall()
            manifest = json.loads(mbytes)
        except Exception:  # flac exists but manifest missing/corrupt — merge audio anyway
            log.warning("manifest unreadable for %s — merging audio without it", base)
        return flac, manifest

    def close(self) -> None:
        if self._svc is not None:
            self._svc.close()
            self._svc = None
