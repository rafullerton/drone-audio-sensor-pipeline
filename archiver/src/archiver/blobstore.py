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

    # --- durable pre-ACK outbox ----------------------------------------------
    # Each read burst is persisted here BEFORE it is acked, so a crash before the
    # hourly flush recovers the audio from blob (durable) instead of the trimmed
    # Redis stream. The flush deletes a device-hour's outbox blobs once its hourly
    # FLAC is durably written. Lives under a SEPARATE outbox_prefix (never matched
    # by the prod/ + sim/ lifecycle rules) so it is not tiered; a belt-and-braces
    # lifecycle delete-rule on the outbox prefix cleans any orphan a permanent crash
    # would leave. `msg_id` is encoded into the name (unique) so re-writes are idempotent.
    def write_outbox(self, *, origin: str, device_id: str, seq: int, captured_ms: int,
                     msg_id: str | None, flac: bytes, sample_rate: int, site: str,
                     codec: str, bypass_voice: bool, src_stream: str) -> str:
        assert self._svc is not None, "connect() first"
        safe = re.sub(r"[^A-Za-z0-9]", "-", msg_id or f"{captured_ms}-{seq}")
        name = f"{self._cfg.outbox_prefix}/{self.prefix_for(origin)}/{device_id}/{int(captured_ms)}_{int(seq)}_{safe}.flac"
        md = {"origin": origin, "device_id": device_id, "seq": str(int(seq)),
              "captured_ms": str(int(captured_ms)), "sample_rate": str(int(sample_rate or 0)),
              "site": site or "", "codec": codec or "flac",
              "bypass_voice": "1" if bypass_voice else "0", "src_stream": src_stream or "",
              "msg_id": msg_id or ""}
        self._svc.get_container_client(self._cfg.container).upload_blob(
            name=name, data=flac, overwrite=True, metadata=md)
        return name

    def delete_outbox(self, names) -> None:
        """Delete outbox blobs after their hour is durably archived. Best-effort;
        an already-gone blob is fine (idempotent cleanup)."""
        if not names or self._svc is None:
            return
        container = self._svc.get_container_client(self._cfg.container)
        for n in names:
            try:
                container.delete_blob(n)
            except ResourceNotFoundError:
                pass
            except Exception as e:  # noqa: BLE001 — one bad delete must not wedge the flush
                log.warning("outbox delete failed for %s: %s", n, e)

    def recover_outbox(self, modified_before=None):
        """Yield pending outbox bursts (as dicts, incl. blob name) for re-bucketing —
        the audio a crash left un-compacted. The caller rebuilds Bursts and re-adds
        them; the normal flush then compacts + deletes.

        modified_before (a UTC datetime): skip blobs newer than this WITHOUT
        downloading them. Startup recovery passes None (recover everything); the
        periodic reconcile passes a past-flush-horizon cutoff so it only re-scans
        stale orphans and never disturbs (or re-downloads) in-flight blobs."""
        if self._svc is None:
            return
        container = self._svc.get_container_client(self._cfg.container)
        for props in container.list_blobs(name_starts_with=f"{self._cfg.outbox_prefix}/",
                                          include=["metadata"]):
            if modified_before is not None:
                lm = getattr(props, "last_modified", None)
                if lm is not None and lm > modified_before:
                    continue  # too new — likely in-flight; don't touch or download it
            md = props.metadata or {}
            try:
                flac = container.download_blob(props.name).readall()
            except ResourceNotFoundError:
                continue
            yield {"name": props.name, "flac": flac,
                   "device_id": md.get("device_id", ""), "origin": md.get("origin", "prod"),
                   "seq": int(md.get("seq") or 0), "captured_ms": int(md.get("captured_ms") or 0),
                   "sample_rate": int(md.get("sample_rate") or 0), "site": md.get("site", ""),
                   "codec": md.get("codec", "flac"), "bypass_voice": md.get("bypass_voice") == "1",
                   "src_stream": md.get("src_stream", ""), "msg_id": (md.get("msg_id") or None),
                   "last_modified": getattr(props, "last_modified", None)}

    def close(self) -> None:
        if self._svc is not None:
            self._svc.close()
            self._svc = None
