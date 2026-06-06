"""Azure Blob writer.

Blob layout (under the container, default ``audio``):

    <prefix>/<device_id>/<YYYY>/<MM>/<DD>/<HH>.flac
    <prefix>/<device_id>/<YYYY>/<MM>/<DD>/<HH>.manifest.json

``prefix`` is ``sim`` or ``prod`` by burst origin. The Terraform lifecycle
rules match on ``<container>/sim/`` and ``<container>/prod/``.

Auth: a connection string (Azurite or account key) if provided, otherwise an
account URL + DefaultAzureCredential (managed identity in Azure).
"""

from __future__ import annotations

import logging

from azure.storage.blob import BlobServiceClient, StandardBlobTier

log = logging.getLogger("archiver.blobstore")

_TIERS = {
    "hot": StandardBlobTier.HOT,
    "cool": StandardBlobTier.COOL,
    "cold": StandardBlobTier.COLD,
    "archive": StandardBlobTier.ARCHIVE,
}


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
        self, *, origin: str, device_id: str, hour_key: str, flac: bytes, manifest: bytes
    ) -> str:
        assert self._svc is not None, "connect() first"
        prefix = self.prefix_for(origin)
        base = f"{prefix}/{device_id}/{hour_key}"
        tier = _TIERS.get(self.upload_tier_for(origin).lower())
        container = self._svc.get_container_client(self._cfg.container)
        container.upload_blob(
            name=f"{base}.flac", data=flac, overwrite=True, standard_blob_tier=tier
        )
        container.upload_blob(
            name=f"{base}.manifest.json", data=manifest, overwrite=True, standard_blob_tier=tier
        )
        log.info(
            "wrote %s.flac (%d bytes, tier=%s) + manifest",
            base,
            len(flac),
            tier.value if tier else "default",
        )
        return f"{self._cfg.container}/{base}.flac"

    def close(self) -> None:
        if self._svc is not None:
            self._svc.close()
            self._svc = None
