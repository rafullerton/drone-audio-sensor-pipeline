"""Azure Blob writer.

Blob layout (under the container, default ``audio``):

    <prefix>/<device_id>/<YYYY>/<MM>/<DD>/<HH>.revisions/<sha>.flac
    <manifest_prefix>/<prefix>/<device_id>/<YYYY>/.../<HH>.manifest.json

``prefix`` is ``sim`` or ``prod`` by burst origin; the Terraform lifecycle rules
match on ``<container>/sim/`` and ``<container>/prod/`` to age the AUDIO. The
manifest is written under a SEPARATE ``manifest_prefix`` (default ``manifests``)
so the audio's archive lifecycle never tiers it — per-hour metadata stays online
(Cool) and is readable without rehydrating the FLAC.

The manifest is the single atomic commit record.  It points at an immutable,
content-addressed FLAC revision; readers fetch the manifest first and then that
exact revision.  A renewable per-hour blob lease serializes read/merge/commit,
and a durable ``.pending.json`` record lets an interrupted publication roll the
exact candidate forward rather than merging it a second time.  Azure cannot
atomically overwrite two independent blobs, so this indirection is what makes a
FLAC + manifest pair atomic.

Each FLAC revision also gets blob **index tags**
(origin/device/site/day/archive_sha). ``Find Blobs by Tags`` discovers physical
revisions across any tier without rehydration; the stable manifest's
``_archive_commit.audio_sha256`` identifies which discovered revision is the
committed one. This distinction matters because failed and superseded immutable
candidates are intentionally retained.

Auth: a connection string (Azurite or account key) if provided, otherwise an
account URL + DefaultAzureCredential (managed identity in Azure).
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable

from azure.core import MatchConditions
from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.storage.blob import (
    BlobLeaseClient,
    BlobServiceClient,
    RehydratePriority,
    StandardBlobTier,
)

import soundfile as sf

from .packager import (
    DEFAULT_MAX_ARCHIVE_PCM_BYTES,
    SemanticBurstConflict,
    SemanticBurstIdentityError,
    _decode,
    manifest_includes,
    merge_hourly,
    pcm_sha256 as hash_pcm_sha256,
    semantic_identity,
)

log = logging.getLogger("archiver.blobstore")

_TIERS = {
    "hot": StandardBlobTier.HOT,
    "cool": StandardBlobTier.COOL,
    "cold": StandardBlobTier.COLD,
    "archive": StandardBlobTier.ARCHIVE,
}

_MAX_CONTROL_BLOB_BYTES = 16 * 1024 * 1024

# Azure blob index tag values allow only [A-Za-z0-9 +-./:=_] (<=256 chars).
# Site labels are free-form ("East of main house / Tunnel link", "(phone 3)"),
# so sanitize before tagging — an invalid tag fails the whole upload.
_TAG_DISALLOWED = re.compile(r"[^A-Za-z0-9 +\-./:=_]")

_COMMIT_KEY = "_archive_commit"
_COMMIT_SCHEMA = 2
_LEASE_SECONDS = 60
_LEASE_RENEW_SECONDS = 20
_LEASE_WAIT_SECONDS = 120
_OUTBOX_MAX_SOURCE_IDS = 64
_REVISION_VERIFY_CHUNK_BYTES = 4 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class HourCommitConflict(RuntimeError):
    """The manifest changed despite the hour lease (lease loss/fencing event)."""


class HourCommitCorrupt(RuntimeError):
    """A committed manifest references missing or hash-mismatched audio."""


class ArchivedRevisionRehydrating(RuntimeError):
    """A committed Archive-tier revision is being restored for a later retry.

    This is deliberately a transient publication error.  Callers must retain
    their source/outbox/queue ownership and retry after Azure finishes the
    asynchronous rehydration; no manifest mutation is safe until the old audio
    can be read and merged.
    """


@dataclass(frozen=True)
class HourCommit:
    """The exact device-hour generation made visible by the manifest commit."""

    flac: bytes
    manifest: dict
    # Content-addressed path consumers should read.
    blob_path: str
    # Stable legacy path used only as the Cosmos document identity.  It need not
    # exist for schema-v2 archives; keeping it stable prevents one catalog row per
    # revision when a late burst reopens an hour.
    catalog_id_path: str
    # Tier observed from the exact immutable revision after the manifest commit.
    # This can differ from the configured upload tier when a content-addressed
    # revision was reused or rehydrated.
    blob_tier: str = ""


@dataclass(frozen=True)
class _HourSnapshot:
    flac: bytes
    manifest: dict
    manifest_etag: str | None
    audio_name: str


def _tag_value(v: str) -> str:
    return _TAG_DISALLOWED.sub("_", str(v))[:256]


def _manifest_bytes(manifest: dict) -> bytes:
    return json.dumps(manifest, indent=2, sort_keys=True).encode()


def _control_bytes(document: dict, *, label: str) -> bytes:
    payload = _manifest_bytes(document)
    if len(payload) > _MAX_CONTROL_BLOB_BYTES:
        raise HourCommitCorrupt(
            f"{label} exceeds {_MAX_CONTROL_BLOB_BYTES} bytes"
        )
    return payload


def _etag(downloader) -> str | None:
    props = getattr(downloader, "properties", None)
    if isinstance(props, dict):
        return props.get("etag")
    return getattr(props, "etag", None)


def _property(value, name: str, default=None):
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _enum_value(value) -> str:
    return str(getattr(value, "value", value) or "").strip()


def _tier_name(properties) -> str:
    raw = _property(properties, "blob_tier")
    if raw is None:
        raw = _property(properties, "access_tier")
    value = _enum_value(raw)
    canonical = {
        "hot": "Hot",
        "cool": "Cool",
        "cold": "Cold",
        "archive": "Archive",
    }
    return canonical.get(value.lower(), value)


def _is_blob_archived(exc: BaseException) -> bool:
    return _enum_value(getattr(exc, "error_code", "")).lower() == "blobarchived"


def _includes(committed: dict, incoming: dict) -> bool:
    """True when every auditable incoming burst is already committed."""
    return manifest_includes(committed, incoming)


def _validated_legacy_flac(
    flac: bytes,
    manifest: dict,
    name: str,
    *,
    max_pcm_bytes: int = DEFAULT_MAX_ARCHIVE_PCM_BYTES,
) -> bytes:
    """Repair the old FLAC-first partial-write shape using committed metadata.

    The legacy writer built updates as ``old PCM + new PCM`` and overwrote the
    FLAC before its manifest.  If that second upload failed, the still-committed
    old manifest tells us the exact length of the valid prefix.  Returning that
    prefix prevents the retry from appending the same candidate again.
    """
    expected = manifest.get("total_samples")
    if not isinstance(expected, int) or expected < 0:
        return flac
    sample_rate = int(manifest.get("sample_rate") or 16000)
    pcm = _decode(
        flac, "flac", sample_rate, max_pcm_bytes=max_pcm_bytes
    )
    actual = len(pcm)
    if actual < expected:
        raise HourCommitCorrupt(
            f"legacy audio is shorter than its committed manifest: "
            f"{name} ({actual} < {expected})"
        )
    if actual == expected:
        return flac
    log.critical(
        "repairing legacy partial publish %s: manifest commits %d/%d samples",
        name, expected, actual,
    )
    buf = io.BytesIO()
    sf.write(buf, pcm[:expected], sample_rate, format="FLAC", subtype="PCM_16")
    return buf.getvalue()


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

    def _names(self, origin: str, device_id: str, hour_key: str) -> tuple[str, str, str, str]:
        base = f"{self.prefix_for(origin)}/{device_id}/{hour_key}"
        manifest_name = f"{self._cfg.manifest_prefix}/{base}.manifest.json"
        return (
            base,
            manifest_name,
            f"{manifest_name}.pending.json",
            f"{manifest_name}.lock",
        )

    def manifest_path_for(self, origin: str, device_id: str, hour_key: str) -> str:
        """Stable online manifest path proving the current immutable revision."""
        _, manifest_name, _, _ = self._names(origin, device_id, hour_key)
        return f"{self._cfg.container}/{manifest_name}"

    def claim_partition_layout(
        self,
        *,
        origin: str,
        device_id: str,
        clock_hour_key: str,
        window_seconds: int,
    ) -> int:
        """Atomically fence one clock hour to a canonical key family.

        Exact ``HH`` and ``HH-MMSS`` manifests use disjoint leases, so two empty-
        hour writers with configuration drift could otherwise both commit before
        either Cosmos query observes the other.  This small immutable marker is
        created with ``If-None-Match`` semantics.  Every publisher validates it
        after consulting the authoritative catalog; a conflicting family fails
        before any audio/manifest mutation.  The marker is operational fencing,
        not a discovery index—Cosmos remains the reader-facing authority.
        """

        if window_seconds not in {900, 3600}:
            raise HourCommitConflict(
                f"unsupported archive partition window: {window_seconds}"
            )
        assert self._svc is not None, "connect() first"
        base = f"{self.prefix_for(origin)}/{device_id}/{clock_hour_key}"
        marker_name = f"{self._cfg.manifest_prefix}/{base}.partition.json"
        payload = _control_bytes({
            "schema_version": 1,
            "clock_hour": clock_hour_key,
            "window_seconds": window_seconds,
        }, label="archive partition marker")
        container = self._svc.get_container_client(self._cfg.container)
        try:
            container.upload_blob(
                name=marker_name,
                data=payload,
                overwrite=False,
                standard_blob_tier=_TIERS.get(self._cfg.manifest_tier.lower()),
            )
        except ResourceExistsError:
            pass

        try:
            actual, _etag_value = self._download(
                container,
                marker_name,
                max_bytes=_MAX_CONTROL_BLOB_BYTES,
            )
            marker = json.loads(actual)
        except (ResourceNotFoundError, TypeError, ValueError) as exc:
            raise HourCommitCorrupt(
                f"archive partition marker is missing or invalid: {marker_name}"
            ) from exc
        actual_window = marker.get("window_seconds") if isinstance(marker, dict) else None
        if (
            not isinstance(marker, dict)
            or marker.get("schema_version") != 1
            or marker.get("clock_hour") != clock_hour_key
            or type(actual_window) is not int
            or actual_window not in {900, 3600}
            or set(marker) != {"schema_version", "clock_hour", "window_seconds"}
        ):
            raise HourCommitCorrupt(
                f"archive partition marker is invalid: {marker_name}: {marker!r}"
            )
        # The first atomic create is the durable winner.  A caller proposing the
        # other family adapts before bucketing; publication independently checks
        # that the bucket it received matches this returned value.
        return actual_window

    @staticmethod
    def _lease_busy(exc: BaseException) -> bool:
        code = str(getattr(exc, "error_code", "") or "").lower()
        message = str(exc).lower()
        return (
            isinstance(exc, ResourceExistsError)
            or "leasealreadypresent" in code
            or "leaseisbreaking" in code
            or "already present" in message
        )

    @contextmanager
    def _hour_lease(self, container, lock_name: str):
        """Acquire and renew a finite per-hour lease.

        A finite lease self-recovers when a process is killed.  The renewer keeps
        long FLAC merges fenced, and the manifest ETag CAS remains a second fence
        if renewal is ever lost.
        """
        lock_blob = container.get_blob_client(lock_name)
        try:
            # Reads do not require the active lease ID. Avoid issuing a create PUT
            # against an already-leased lock blob, which Azure can reject as
            # LeaseIdMissing before evaluating If-None-Match.
            lock_blob.get_blob_properties()
        except ResourceNotFoundError:
            try:
                lock_blob.upload_blob(b"", overwrite=False)
            except ResourceExistsError:  # another replica won the create race
                pass

        deadline = time.monotonic() + _LEASE_WAIT_SECONDS
        lease = None
        while lease is None:
            candidate = BlobLeaseClient(lock_blob)
            try:
                candidate.acquire(lease_duration=_LEASE_SECONDS)
                lease = candidate
            except HttpResponseError as exc:
                if not self._lease_busy(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)

        stop = threading.Event()
        renewal_error: list[BaseException] = []

        def renew() -> None:
            while not stop.wait(_LEASE_RENEW_SECONDS):
                try:
                    lease.renew()
                except BaseException as exc:  # noqa: BLE001 - surfaced by check()
                    renewal_error.append(exc)
                    return

        thread = threading.Thread(
            target=renew, name="archiver-hour-lease", daemon=True
        )
        thread.start()

        def check() -> None:
            if renewal_error:
                raise HourCommitConflict(
                    f"lost per-hour lease for {lock_name}: {renewal_error[0]}"
                ) from renewal_error[0]

        try:
            yield check
            check()
        finally:
            stop.set()
            thread.join(timeout=2)
            try:
                lease.release()
            except Exception as exc:  # lease may have expired; the CAS is the fence
                log.warning("hour lease release failed for %s: %s", lock_name, exc)

    @staticmethod
    def _download(
        container, name: str, *, max_bytes: int | None = None
    ) -> tuple[bytes, str | None]:
        downloader = container.download_blob(name)
        properties = _property(downloader, "properties")
        declared_size = _property(downloader, "size")
        if declared_size is None:
            declared_size = _property(downloader, "content_length")
        if declared_size is None:
            declared_size = _property(properties, "size")
        if declared_size is None:
            declared_size = _property(properties, "content_length")
        if max_bytes is not None and declared_size is not None:
            try:
                declared_size = int(declared_size)
            except (TypeError, ValueError) as exc:
                raise HourCommitCorrupt(
                    f"blob returned an invalid length: {name}"
                ) from exc
            if declared_size < 0 or declared_size > max_bytes:
                raise HourCommitCorrupt(
                    f"blob exceeds bounded download limit: {name} "
                    f"({declared_size} > {max_bytes})"
                )

        chunks = getattr(downloader, "chunks", None)
        if max_bytes is not None and callable(chunks):
            parts: list[bytes] = []
            actual_size = 0
            for chunk in chunks():
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    raise HourCommitCorrupt(
                        f"blob returned a non-bytes chunk: {name}"
                    )
                actual_size += len(chunk)
                if actual_size > max_bytes:
                    raise HourCommitCorrupt(
                        f"blob exceeds bounded download limit: {name}"
                    )
                parts.append(bytes(chunk))
            data = b"".join(parts)
        else:
            # Test doubles and old SDKs may expose readall only. Production Azure
            # exposes a declared response length and chunks; the postcondition
            # still prevents oversized bytes from reaching a decoder.
            data = downloader.readall()
            if max_bytes is not None and len(data) > max_bytes:
                raise HourCommitCorrupt(
                    f"blob exceeds bounded download limit: {name}"
                )
        if declared_size is not None and len(data) != declared_size:
            raise HourCommitCorrupt(
                f"blob download length changed or was truncated: {name}"
            )
        # Never pair downloaded bytes with a later HEAD's ETag: the blob could
        # change between requests and an old manifest would then pass If-Match
        # against the newer generation. Azure GET supplies the exact response
        # ETag; absence fails closed downstream instead of using a racy fallback.
        return data, _etag(downloader)

    @staticmethod
    def _raise_rehydrating(container, audio_name: str) -> None:
        """Start at most one Standard-priority Cool restore, then fail transiently.

        A queue redelivery may arrive many times during Azure's asynchronous
        restore window.  ``archive_status`` bounds those retries to one tier
        request instead of submitting a new request on every delivery.
        """
        blob = container.get_blob_client(audio_name)
        properties = blob.get_blob_properties()
        tier = _tier_name(properties)
        status = _enum_value(_property(properties, "archive_status")).lower()
        pending = status.startswith("rehydrate-pending-to-")
        if tier.lower() == "archive" and not pending:
            blob.set_standard_blob_tier(
                StandardBlobTier.COOL,
                rehydrate_priority=RehydratePriority.STANDARD,
            )
            status = "rehydrate-pending-to-cool"
            log.warning(
                "requested Standard-priority Cool rehydration for committed %s",
                audio_name,
            )
        elif pending:
            log.info("committed revision rehydration still pending: %s", audio_name)
        else:
            # The tier may have completed between the failed GET and this HEAD.
            # Retry the complete manifest-first read rather than pairing requests
            # from two different tier states in this publication attempt.
            log.info(
                "committed revision tier changed to %s after archived GET: %s",
                tier or "unknown",
                audio_name,
            )
        raise ArchivedRevisionRehydrating(
            f"committed revision is unavailable while Azure rehydrates it "
            f"to Cool: {audio_name} ({status or tier or 'Archive'})"
        )

    @classmethod
    def _current_revision_tier(cls, container, audio_name: str) -> str:
        properties = container.get_blob_client(audio_name).get_blob_properties()
        tier = _tier_name(properties)
        if tier.lower() == "archive":
            cls._raise_rehydrating(container, audio_name)
        if not tier:
            raise HourCommitCorrupt(
                f"committed revision returned no access tier: {audio_name}"
            )
        return tier

    def _read_committed(
        self,
        container,
        *,
        base: str,
        manifest_name: str,
        max_pcm_bytes: int = DEFAULT_MAX_ARCHIVE_PCM_BYTES,
    ) -> _HourSnapshot | None:
        """Read the atomic manifest pointer first, then its immutable FLAC.

        A v1 archive has no pointer metadata and falls back to the old stable
        ``<hour>.flac`` path.  This keeps already-written production data readable
        while every new commit uses schema v2.
        """
        try:
            manifest_bytes, manifest_etag = self._download(
                container,
                manifest_name,
                max_bytes=_MAX_CONTROL_BLOB_BYTES,
            )
        except ResourceNotFoundError:
            # A legacy FLAC without its manifest is the exact interrupted state
            # that used to turn an 8k retry into 16k: there is no burst identity or
            # commit proof, so it must never become merge input.  Leave the orphan
            # untouched for forensics; the new revision commits independently.
            legacy_name = f"{base}.flac"
            try:
                self._download(container, legacy_name, max_bytes=max_pcm_bytes)
            except ResourceNotFoundError:
                pass
            else:
                log.critical(
                    "ignoring uncommitted legacy FLAC without manifest: %s", legacy_name
                )
            return None

        try:
            manifest = json.loads(manifest_bytes)
        except (TypeError, ValueError) as exc:
            raise HourCommitCorrupt(f"manifest is invalid JSON: {manifest_name}") from exc

        commit = manifest.get(_COMMIT_KEY) or {}
        audio_name = commit.get("audio_blob") or f"{base}.flac"
        try:
            flac, _ = self._download(
                container, audio_name, max_bytes=max_pcm_bytes
            )
        except ResourceNotFoundError as exc:
            raise HourCommitCorrupt(
                f"committed manifest {manifest_name} references missing {audio_name}"
            ) from exc
        except HttpResponseError as exc:
            if not _is_blob_archived(exc):
                raise
            self._raise_rehydrating(container, audio_name)
        expected_sha = commit.get("audio_sha256")
        if expected_sha and hashlib.sha256(flac).hexdigest() != expected_sha:
            raise HourCommitCorrupt(
                f"committed audio hash mismatch: {audio_name}"
            )
        if not commit:
            flac = _validated_legacy_flac(
                flac,
                manifest,
                audio_name,
                max_pcm_bytes=max_pcm_bytes,
            )
        return _HourSnapshot(flac, manifest, manifest_etag, audio_name)

    @staticmethod
    def _pending_snapshot(
        container,
        pending: dict,
        *,
        max_pcm_bytes: int = DEFAULT_MAX_ARCHIVE_PCM_BYTES,
    ) -> _HourSnapshot:
        audio_name = pending["audio_blob"]
        raw_expected_bytes = pending.get("audio_bytes")
        try:
            expected_bytes = (
                None if raw_expected_bytes is None else int(raw_expected_bytes)
            )
        except (TypeError, ValueError) as exc:
            raise HourCommitCorrupt(
                f"pending audio length is invalid: {audio_name}"
            ) from exc
        flac, _ = BlobStore._verify_revision(
            container,
            audio_name,
            expected_sha256=pending["audio_sha256"],
            expected_bytes=expected_bytes,
            retain_bytes=True,
            max_retain_bytes=max_pcm_bytes,
        )
        assert flac is not None
        return _HourSnapshot(flac, pending["manifest"], None, audio_name)

    @staticmethod
    def _verify_revision(
        container,
        audio_name: str,
        *,
        expected_sha256: str,
        expected_bytes: int | None,
        retain_bytes: bool = False,
        max_retain_bytes: int | None = None,
    ) -> tuple[bytes | None, str]:
        """Re-read one staged revision under its exact ETag before publication.

        A content-addressed name is an identity convention, not proof that an
        existing Blob actually contains those bytes.  This check covers both a
        newly uploaded revision and the create-conflict/reuse path.  The stable
        manifest must never point at a revision that was not read back in full.
        Range requests cap each mandatory verification allocation at 4 MiB;
        pending recovery can explicitly retain the verified bytes for merging.
        """
        blob = container.get_blob_client(audio_name)
        properties = blob.get_blob_properties()
        if isinstance(properties, dict):
            etag = properties.get("etag")
            declared_size = properties.get(
                "size", properties.get("content_length")
            )
        else:
            etag = getattr(properties, "etag", None)
            declared_size = getattr(properties, "size", None)
            if declared_size is None:
                declared_size = getattr(properties, "content_length", None)
        if not etag:
            raise HourCommitCorrupt(
                f"staged revision returned no ETag: {audio_name}"
            )
        try:
            declared_size = int(declared_size)
        except (TypeError, ValueError) as exc:
            raise HourCommitCorrupt(
                f"staged revision returned no valid length: {audio_name}"
            ) from exc
        if declared_size < 0:
            raise HourCommitCorrupt(
                f"staged revision returned a negative length: {audio_name}"
            )
        if (
            retain_bytes
            and max_retain_bytes is not None
            and declared_size > max_retain_bytes
        ):
            raise HourCommitCorrupt(
                f"staged revision exceeds bounded retain limit: {audio_name} "
                f"({declared_size} > {max_retain_bytes})"
            )
        if (
            expected_bytes is not None
            and declared_size != expected_bytes
        ):
            raise HourCommitCorrupt(
                f"staged revision length mismatch: {audio_name} "
                f"({declared_size} != {expected_bytes})"
            )

        digest = hashlib.sha256()
        retained = io.BytesIO() if retain_bytes else None
        verified_bytes = 0
        try:
            while verified_bytes < declared_size:
                requested = min(
                    _REVISION_VERIFY_CHUNK_BYTES,
                    declared_size - verified_bytes,
                )
                downloader = blob.download_blob(
                    offset=verified_bytes,
                    length=requested,
                    etag=etag,
                    match_condition=MatchConditions.IfNotModified,
                )
                range_bytes = 0
                for chunk in downloader.chunks():
                    if not isinstance(chunk, (bytes, bytearray, memoryview)):
                        raise HourCommitCorrupt(
                            f"staged revision returned a non-bytes chunk: {audio_name}"
                        )
                    chunk_size = len(chunk)
                    if (
                        chunk_size > _REVISION_VERIFY_CHUNK_BYTES
                        or range_bytes + chunk_size > requested
                    ):
                        raise HourCommitCorrupt(
                            f"staged revision returned an oversized chunk: {audio_name}"
                        )
                    digest.update(chunk)
                    if retained is not None:
                        retained.write(chunk)
                    range_bytes += chunk_size
                if range_bytes != requested:
                    raise HourCommitCorrupt(
                        f"staged revision range was truncated: {audio_name}"
                    )
                verified_bytes += range_bytes
        except ResourceModifiedError as exc:
            raise HourCommitConflict(
                f"staged revision changed during verification: {audio_name}"
            ) from exc
        actual_sha256 = digest.hexdigest()
        if (
            expected_bytes is not None and verified_bytes != expected_bytes
            or actual_sha256 != expected_sha256
        ):
            raise HourCommitCorrupt(
                f"staged revision bytes do not match content address: {audio_name}"
            )
        return retained.getvalue() if retained is not None else None, str(etag)

    @staticmethod
    def _delete_pending(container, pending_name: str) -> None:
        try:
            container.delete_blob(pending_name)
        except ResourceNotFoundError:
            pass
        except Exception as exc:  # cleanup is recoverable on the next commit
            log.warning("pending commit cleanup failed for %s: %s", pending_name, exc)

    def _cas_manifest(self, container, manifest_name: str, manifest: dict,
                      expected_etag: str | None) -> None:
        client = container.get_blob_client(manifest_name)
        tier = _TIERS.get(self._cfg.manifest_tier.lower())
        payload = _control_bytes(manifest, label="archive manifest")
        try:
            if expected_etag is None:
                client.upload_blob(
                    payload, overwrite=False,
                    standard_blob_tier=tier,
                )
            else:
                client.upload_blob(
                    payload, overwrite=True,
                    etag=expected_etag,
                    match_condition=MatchConditions.IfNotModified,
                    standard_blob_tier=tier,
                )
        except (ResourceExistsError, ResourceModifiedError) as exc:
            raise HourCommitConflict(
                f"manifest changed before commit: {manifest_name}"
            ) from exc

    def _recover_pending(
        self, container, *, base: str, manifest_name: str, pending_name: str,
        max_pcm_bytes: int = DEFAULT_MAX_ARCHIVE_PCM_BYTES,
    ) -> tuple[_HourSnapshot | None, _HourSnapshot | None, bool]:
        """Roll an interrupted exact candidate forward when its base still wins.

        Returns ``(committed, superseded_candidate, recovered_exact)``.  The
        second element is only populated after a lease/fencing anomaly changed
        the manifest since the pending record was staged; the caller merges that
        candidate into the new winner rather than dropping either generation.
        ``recovered_exact`` distinguishes an exact roll-forward from an ordinary
        duplicate re-flush, which must still refresh enrichment/audit metadata.
        """
        try:
            raw, _ = self._download(
                container,
                pending_name,
                max_bytes=_MAX_CONTROL_BLOB_BYTES,
            )
        except ResourceNotFoundError:
            return self._read_committed(
                container,
                base=base,
                manifest_name=manifest_name,
                max_pcm_bytes=max_pcm_bytes,
            ), None, False
        try:
            pending = json.loads(raw)
            pending_snapshot = self._pending_snapshot(
                container, pending, max_pcm_bytes=max_pcm_bytes
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise HourCommitCorrupt(f"invalid pending commit: {pending_name}") from exc

        committed = self._read_committed(
            container,
            base=base,
            manifest_name=manifest_name,
            max_pcm_bytes=max_pcm_bytes,
        )
        committed_tx = (
            (committed.manifest.get(_COMMIT_KEY) or {}).get("transaction_id")
            if committed else None
        )
        if committed_tx == pending.get("transaction_id"):
            # Manifest commit succeeded and only cleanup was interrupted.
            self._delete_pending(container, pending_name)
            return committed, None, True

        expected_etag = pending.get("base_manifest_etag")
        actual_etag = committed.manifest_etag if committed else None
        if committed is not None and actual_etag is None:
            raise HourCommitConflict(
                f"manifest GET returned no ETag: {manifest_name}"
            )
        if actual_etag == expected_etag:
            try:
                self._cas_manifest(
                    container, manifest_name, pending_snapshot.manifest, expected_etag
                )
            except HourCommitConflict:
                # A lost lease/fence can still race the CAS.  Re-read and preserve
                # this staged candidate in the subsequent merge.
                committed = self._read_committed(
                    container,
                    base=base,
                    manifest_name=manifest_name,
                    max_pcm_bytes=max_pcm_bytes,
                )
                return committed, pending_snapshot, False
            self._delete_pending(container, pending_name)
            log.info("rolled forward interrupted hourly commit %s", pending["transaction_id"])
            return self._read_committed(
                container,
                base=base,
                manifest_name=manifest_name,
                max_pcm_bytes=max_pcm_bytes,
            ), None, True

        log.warning(
            "pending commit %s was superseded; merging both generations",
            pending.get("transaction_id"),
        )
        return committed, pending_snapshot, False

    def _stage(self, container, *, base: str, manifest_name: str,
               pending_name: str, origin: str, device_id: str, hour_key: str,
               flac: bytes, manifest: dict, expected_etag: str | None,
               site: str | None, check: Callable[[], None]) -> dict:
        """Durably stage one exact candidate before changing the commit record."""
        clean_manifest = dict(manifest)
        clean_manifest.pop(_COMMIT_KEY, None)
        audio_sha = hashlib.sha256(flac).hexdigest()
        manifest_fingerprint = json.dumps(
            clean_manifest, sort_keys=True, separators=(",", ":")
        ).encode()
        transaction_id = hashlib.sha256(
            audio_sha.encode() + b"\0" + manifest_fingerprint
        ).hexdigest()
        audio_name = f"{base}.revisions/{audio_sha}.flac"
        final_manifest = {
            **clean_manifest,
            _COMMIT_KEY: {
                "schema_version": _COMMIT_SCHEMA,
                "transaction_id": transaction_id,
                "audio_blob": audio_name,
                "audio_sha256": audio_sha,
            },
        }

        tags = {
            "origin": _tag_value(origin),
            "device": _tag_value(device_id),
            "day": _tag_value(hour_key[:10]),
            # Every physical revision is discoverable, but only the content hash
            # referenced by the stable manifest is committed. The same bytes can
            # participate in multiple metadata transactions, so tag the immutable
            # audio identity rather than the transaction id.
            "archive_schema": str(_COMMIT_SCHEMA),
            "archive_sha": audio_sha,
        }
        if site:
            tags["site"] = _tag_value(site)
        check()
        try:
            container.upload_blob(
                name=audio_name, data=flac, overwrite=False,
                standard_blob_tier=_TIERS.get(self.upload_tier_for(origin).lower()),
                tags=tags,
            )
        except ResourceExistsError:
            # A retry may reuse this content-addressed path. The mandatory
            # ETag-fenced read-back below, not the name alone, proves its bytes.
            pass

        self._verify_revision(
            container,
            audio_name,
            expected_sha256=audio_sha,
            expected_bytes=len(flac),
        )

        pending = {
            "schema_version": _COMMIT_SCHEMA,
            "transaction_id": transaction_id,
            "base_manifest_etag": expected_etag,
            "audio_blob": audio_name,
            "audio_sha256": audio_sha,
            "audio_bytes": len(flac),
            "manifest": final_manifest,
        }
        check()
        pending_bytes = _control_bytes(
            pending, label="archive pending commit"
        )
        container.upload_blob(
            name=pending_name, data=pending_bytes, overwrite=True,
            standard_blob_tier=_TIERS.get(self._cfg.manifest_tier.lower()),
        )
        return pending

    def commit_hour(
        self, *, origin: str, device_id: str, hour_key: str, flac: bytes,
        manifest: dict, site: str | None = None,
        enrich: Callable[[dict], dict] | None = None,
        on_committed: Callable[[HourCommit], None] | None = None,
        max_pcm_bytes: int = DEFAULT_MAX_ARCHIVE_PCM_BYTES,
    ) -> HourCommit:
        """Merge and atomically publish an hourly generation.

        ``flac``/``manifest`` describe only the caller's newly flushed bucket.
        The existing committed generation is read and merged *under the hour
        lease*.  Publication writes an immutable FLAC first, then conditionally
        swaps the stable manifest pointer.  Until that one CAS succeeds, readers
        continue to see the complete prior pair. ``on_committed`` runs while the
        same hour lease is still held; callers use it for ordered publication of
        secondary indexes that must never regress to an older revision.
        """
        assert self._svc is not None, "connect() first"
        base, manifest_name, pending_name, lock_name = self._names(
            origin, device_id, hour_key
        )
        container = self._svc.get_container_client(self._cfg.container)
        with self._hour_lease(container, lock_name) as check:
            committed, pending_candidate, recovered_exact = self._recover_pending(
                container, base=base, manifest_name=manifest_name,
                pending_name=pending_name,
                max_pcm_bytes=max_pcm_bytes,
            )
            if committed is not None and committed.manifest_etag is None:
                raise HourCommitConflict(
                    f"manifest GET returned no ETag: {manifest_name}"
                )
            # The common retry path: the durable pending candidate was just rolled
            # forward and already contains this outbox bucket.  Return it verbatim;
            # do not re-merge or bump flush_count.
            if (
                committed is not None
                and committed.manifest.get(_COMMIT_KEY)
                and pending_candidate is None
                and recovered_exact
                and _includes(committed.manifest, manifest)
            ):
                result = self._result(container, base, committed)
                if on_committed is not None:
                    check()
                    on_committed(result)
                    check()
                return result

            candidate_flac = flac
            candidate_manifest = dict(manifest)
            sr = int(candidate_manifest.get("sample_rate") or 0)
            if committed is not None:
                candidate_flac, candidate_manifest = merge_hourly(
                    committed.flac, committed.manifest,
                    candidate_flac, candidate_manifest, sr,
                    max_pcm_bytes=max_pcm_bytes,
                )
            if pending_candidate is not None:
                if committed is None:
                    candidate_flac = pending_candidate.flac
                    candidate_manifest = dict(pending_candidate.manifest)
                else:
                    # It was based on an older ETag; merge it after the current
                    # winner, then merge the caller's input once more below.  Burst
                    # identities make both steps idempotent.
                    candidate_flac, candidate_manifest = merge_hourly(
                        committed.flac, committed.manifest,
                        pending_candidate.flac, pending_candidate.manifest, sr,
                        max_pcm_bytes=max_pcm_bytes,
                    )
                if not _includes(candidate_manifest, manifest):
                    candidate_flac, candidate_manifest = merge_hourly(
                        candidate_flac, candidate_manifest,
                        flac, manifest, sr,
                        max_pcm_bytes=max_pcm_bytes,
                    )

            candidate_manifest.pop(_COMMIT_KEY, None)
            if enrich is not None:
                candidate_manifest = enrich(candidate_manifest)
            expected_etag = committed.manifest_etag if committed else None
            pending = self._stage(
                container, base=base, manifest_name=manifest_name,
                pending_name=pending_name, origin=origin, device_id=device_id,
                hour_key=hour_key, flac=candidate_flac,
                manifest=candidate_manifest, expected_etag=expected_etag,
                site=site, check=check,
            )
            check()
            self._cas_manifest(
                container, manifest_name, pending["manifest"], expected_etag
            )
            snapshot = _HourSnapshot(
                candidate_flac, pending["manifest"], None, pending["audio_blob"]
            )
            log.info(
                "committed %s -> %s (%d bytes, tx=%s)",
                manifest_name, pending["audio_blob"], len(candidate_flac),
                pending["transaction_id"][:12],
            )
            result = self._result(container, base, snapshot)
            if on_committed is not None:
                check()
                on_committed(result)
                check()
            self._delete_pending(container, pending_name)
            return result

    def _result(self, container, base: str, snapshot: _HourSnapshot) -> HourCommit:
        return HourCommit(
            flac=snapshot.flac,
            manifest=snapshot.manifest,
            blob_path=f"{self._cfg.container}/{snapshot.audio_name}",
            catalog_id_path=f"{self._cfg.container}/{base}.flac",
            blob_tier=self._current_revision_tier(container, snapshot.audio_name),
        )

    def write_hour(
        self, *, origin: str, device_id: str, hour_key: str, flac: bytes,
        manifest: bytes, site: str | None = None
    ) -> str:
        """Backward-compatible wrapper around the transactional API."""
        return self.commit_hour(
            origin=origin, device_id=device_id, hour_key=hour_key, flac=flac,
            manifest=json.loads(manifest), site=site,
        ).blob_path

    def read_hour(
        self, *, origin: str, device_id: str, hour_key: str
    ) -> tuple[bytes, dict] | None:
        """Return the exact committed pair, reading the manifest pointer first."""
        assert self._svc is not None, "connect() first"
        base, manifest_name, _, _ = self._names(origin, device_id, hour_key)
        container = self._svc.get_container_client(self._cfg.container)
        snapshot = self._read_committed(
            container,
            base=base,
            manifest_name=manifest_name,
            max_pcm_bytes=DEFAULT_MAX_ARCHIVE_PCM_BYTES,
        )
        return (snapshot.flac, snapshot.manifest) if snapshot is not None else None

    def is_current_commit(
        self, *, origin: str, device_id: str, hour_key: str, transaction_id: str,
    ) -> bool:
        """Check the small stable manifest without downloading its FLAC.

        Used as the causal fence for the secondary Cosmos index: a callback whose
        lease was lost must not replace a catalog row after a newer manifest won.
        """
        assert self._svc is not None, "connect() first"
        _, manifest_name, _, _ = self._names(origin, device_id, hour_key)
        container = self._svc.get_container_client(self._cfg.container)
        raw, _ = self._download(
            container,
            manifest_name,
            max_bytes=_MAX_CONTROL_BLOB_BYTES,
        )
        try:
            manifest = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise HourCommitCorrupt(
                f"manifest is invalid JSON: {manifest_name}"
            ) from exc
        return (
            (manifest.get(_COMMIT_KEY) or {}).get("transaction_id")
            == transaction_id
        )

    # --- durable pre-ACK outbox ----------------------------------------------
    # Each read burst is persisted here BEFORE it is acked, so a crash before the
    # hourly flush recovers the audio from blob (durable) instead of the trimmed
    # Redis stream. The flush deletes a device-hour's outbox blobs once its hourly
    # FLAC is durably written. Lives under a SEPARATE outbox_prefix (never matched
    # by the prod/ + sim/ Archive/delete rules); its dedicated policy may lower it
    # to Cool but NEVER time-deletes it. Periodic reconciliation removes a blob
    # only after proving its hourly commit succeeded; the flush may also remove an
    # intentionally voice-stripped copy. Legacy names include stream + Redis id.
    # Semantic names use stream + stable burst id, and retain every source and
    # Redis id in metadata, so exact ZIP retries reuse one audio object without
    # weakening trimmed-PEL durability proof.
    @staticmethod
    def _outbox_msg_ids(metadata: dict) -> set[str]:
        ids = {
            value.strip()
            for value in str(metadata.get("msg_ids") or "").split(",")
            if value.strip()
        }
        if metadata.get("msg_id"):
            ids.add(str(metadata["msg_id"]))
        return ids

    @staticmethod
    def _outbox_source_ids(metadata: dict) -> set[str]:
        ids = {
            value.strip().lower()
            for value in str(metadata.get("source_ids") or "").split(",")
            if value.strip()
        }
        if metadata.get("source_id"):
            ids.add(str(metadata["source_id"]).strip().lower())
        invalid = sorted(value for value in ids if not _SHA256_RE.fullmatch(value))
        if invalid:
            raise SemanticBurstIdentityError(
                "invalid source_id in outbox metadata: expected 64 hex characters"
            )
        if len(ids) > _OUTBOX_MAX_SOURCE_IDS:
            raise SemanticBurstIdentityError(
                f"outbox source provenance exceeds {_OUTBOX_MAX_SOURCE_IDS} aliases"
            )
        return ids

    def _attach_outbox_identity(
        self, blob, msg_id: str, source_id: str, *, identity: tuple[str, str, str],
        captured_ms: int, sample_rate: int, sample_count: int,
        epoch_start_sample: int | None = None, timebase_hz: int | None = None,
    ) -> None:
        """CAS-add Redis/source aliases to one shared semantic outbox object.

        Exact ZIP retries have different Redis ids but one deterministic
        ``burst_id`` object. Keeping both bounded source provenance and Redis ids
        on that object makes crash recovery lossless without uploading the audio
        again. A failed CAS propagates so the Redis entry remains pending.
        """
        source_id = source_id.strip().lower()
        if not _SHA256_RE.fullmatch(source_id):
            raise SemanticBurstIdentityError(
                "invalid source_id: expected 64 hex characters"
            )
        for _ in range(8):
            props = blob.get_blob_properties()
            metadata = dict(getattr(props, "metadata", None) or {})
            existing_identity = semantic_identity(metadata)
            if existing_identity != identity:
                raise SemanticBurstConflict(
                    f"outbox semantic identity conflict: {existing_identity!r} != {identity!r}"
                )
            expected_range = {
                "captured_ms": int(captured_ms), "sample_rate": int(sample_rate),
                "sample_count": int(sample_count),
            }
            if epoch_start_sample is not None and timebase_hz is not None:
                expected_range.update({
                    "epoch_start_sample": int(epoch_start_sample),
                    "timebase_hz": int(timebase_hz),
                })
            range_changed = False
            for field, expected in expected_range.items():
                raw = metadata.get(field)
                if raw not in (None, "") and int(raw) != expected:
                    raise SemanticBurstConflict(
                        f"outbox semantic range conflict for {identity[2]!r}: "
                        f"{field}={raw} != {expected}"
                    )
                if raw in (None, ""):
                    range_changed = True
                metadata[field] = str(expected)
            msg_ids = self._outbox_msg_ids(metadata)
            source_ids = self._outbox_source_ids(metadata)
            if (
                msg_id in msg_ids and source_id in source_ids
                and not range_changed
            ):
                return
            if msg_id:
                msg_ids.add(msg_id)
                metadata["msg_id"] = msg_id
                metadata["msg_ids"] = ",".join(sorted(msg_ids))
            source_ids.add(source_id)
            if len(source_ids) > _OUTBOX_MAX_SOURCE_IDS:
                raise SemanticBurstIdentityError(
                    f"outbox source provenance exceeds {_OUTBOX_MAX_SOURCE_IDS} aliases"
                )
            metadata.setdefault("source_id", source_id)
            metadata["source_ids"] = ",".join(sorted(source_ids))
            try:
                blob.set_blob_metadata(
                    metadata,
                    etag=getattr(props, "etag", None),
                    match_condition=MatchConditions.IfNotModified,
                )
                return
            except ResourceModifiedError:
                continue
        raise RuntimeError("outbox metadata remained contended while recording identity")

    def write_outbox(self, *, origin: str, device_id: str, seq: int, captured_ms: int,
                     msg_id: str | None, flac: bytes, sample_rate: int, site: str,
                     codec: str, bypass_voice: bool, src_stream: str,
                     source_id: str = "", interval_key: str = "",
                     pcm_sha256: str = "", burst_id: str = "",
                     epoch_start_sample: int | None = None,
                     timebase_hz: int | None = None) -> str:
        assert self._svc is not None, "connect() first"
        safe = re.sub(r"[^A-Za-z0-9]", "-", msg_id or f"{captured_ms}-{seq}")
        # Redis ids are unique only inside one stream. The primary app consumes
        # main + segment + hold rings under one outbox prefix, so stream identity
        # must be part of the object key or equal ids/metadata can overwrite.
        stream = src_stream or "main"
        stream_safe = re.sub(r"[^A-Za-z0-9]", "-", stream)[:32] or "main"
        stream_hash = hashlib.sha256(stream.encode()).hexdigest()[:12]
        semantic_entry = {
            "source_id": source_id,
            "interval_key": interval_key,
            "pcm_sha256": pcm_sha256,
            "burst_id": burst_id,
        }
        identity = semantic_identity(semantic_entry)
        timeline_present = (epoch_start_sample is not None, timebase_hz is not None)
        if any(timeline_present) and not all(timeline_present):
            raise SemanticBurstIdentityError(
                "partial exact timeline; epoch_start_sample and timebase_hz are both required"
            )
        if all(timeline_present):
            epoch_start_sample = int(epoch_start_sample)
            timebase_hz = int(timebase_hz)
            if timebase_hz <= 0 or timebase_hz != int(sample_rate):
                raise SemanticBurstIdentityError(
                    "exact timeline timebase_hz must equal the positive sample_rate"
                )
        if identity is None:
            # An opaque Blob generation id is routing provenance, not the
            # stream outbox's semantic source-hash contract. The universal
            # fallback path must still be recoverable after a crash, so do not
            # write it into metadata parsed by _outbox_source_ids(). Canonical
            # publication/ledger ownership remains independent of this copy.
            source_id = ""
            name = (
                f"{self._cfg.outbox_prefix}/{self.prefix_for(origin)}/{device_id}/"
                f"{stream_safe}-{stream_hash}_{int(captured_ms)}_{int(seq)}_{safe}.flac"
            )
        else:
            _, expected_pcm_sha, stable_burst_id = identity
            source_id = str(semantic_entry["source_id"] or "").strip().lower()
            if not _SHA256_RE.fullmatch(source_id):
                raise SemanticBurstIdentityError(
                    "semantic outbox source_id must be a SHA-256 digest"
                )
            interval_key = semantic_entry["interval_key"]
            pcm_sha256 = semantic_entry["pcm_sha256"]
            burst_id = semantic_entry["burst_id"]
            decoded_pcm = _decode(flac, codec, sample_rate)
            actual_pcm_sha = hash_pcm_sha256(decoded_pcm)
            if actual_pcm_sha != expected_pcm_sha:
                raise SemanticBurstIdentityError(
                    f"PCM hash mismatch for burst {stable_burst_id!r}: "
                    f"expected {expected_pcm_sha}, got {actual_pcm_sha}"
                )
            name = (
                f"{self._cfg.outbox_prefix}/{self.prefix_for(origin)}/{device_id}/"
                f"{stream_safe}-{stream_hash}_burst-{stable_burst_id}.flac"
            )
        md = {"origin": origin, "device_id": device_id, "seq": str(int(seq)),
              "captured_ms": str(int(captured_ms)), "sample_rate": str(int(sample_rate or 0)),
              "sample_count": str(len(decoded_pcm)) if identity is not None else "",
              "site": site or "", "codec": codec or "flac",
              "bypass_voice": "1" if bypass_voice else "0", "src_stream": src_stream or "",
              "msg_id": msg_id or "", "msg_ids": msg_id or "",
              "source_id": source_id or "", "interval_key": interval_key or "",
              "source_ids": source_id or "",
              "pcm_sha256": pcm_sha256.lower() if pcm_sha256 else "",
              "burst_id": burst_id or "",
              "epoch_start_sample": (str(epoch_start_sample)
                                     if epoch_start_sample is not None else ""),
              "timebase_hz": str(timebase_hz) if timebase_hz is not None else ""}
        container = self._svc.get_container_client(self._cfg.container)
        if identity is None:
            container.upload_blob(name=name, data=flac, overwrite=True, metadata=md)
            return name

        try:
            container.upload_blob(name=name, data=flac, overwrite=False, metadata=md)
        except ResourceExistsError:
            # Same stream + deterministic burst id must resolve to the same PCM.
            # Verify the existing body before reusing it; a hash disagreement is
            # an explicit semantic conflict, never last-writer-wins.
            existing = container.download_blob(name).readall()
            existing_hash = hash_pcm_sha256(_decode(existing, codec, sample_rate))
            if existing_hash != identity[1]:
                raise SemanticBurstConflict(
                    f"outbox burst id conflict for {identity[2]!r}: "
                    f"{existing_hash} != {identity[1]}"
                )
            self._attach_outbox_identity(
                container.get_blob_client(name), msg_id or "", source_id,
                identity=identity, captured_ms=captured_ms, sample_rate=sample_rate,
                sample_count=len(decoded_pcm),
                epoch_start_sample=epoch_start_sample, timebase_hz=timebase_hz,
            )
        return name

    def delete_outbox(self, names, expected_sources_by_name=None) -> None:
        """Delete outbox blobs after their hour is durably archived. Best-effort;
        an already-gone blob is fine (idempotent cleanup).

        A semantic object can be shared by overlapping replicas. Delete it only
        when its current (ETag-fenced) source set is covered by the bucket that
        just committed; otherwise stale-outbox reconciliation will recover the
        newly attached provenance before cleanup.
        """
        if not names or self._svc is None:
            return
        expected_sources_by_name = expected_sources_by_name or {}
        container = self._svc.get_container_client(self._cfg.container)
        for n in names:
            try:
                expected = set(expected_sources_by_name.get(n) or ())
                if expected:
                    blob = container.get_blob_client(n)
                    props = blob.get_blob_properties()
                    metadata = dict(getattr(props, "metadata", None) or {})
                    actual = self._outbox_source_ids(metadata)
                    if not actual.issubset(expected):
                        log.info(
                            "retaining shared outbox %s: uncommitted source aliases=%s",
                            n, sorted(actual - expected),
                        )
                        continue
                    container.delete_blob(
                        n, etag=getattr(props, "etag", None),
                        match_condition=MatchConditions.IfNotModified,
                    )
                else:
                    container.delete_blob(n)
            except ResourceNotFoundError:
                pass
            except ResourceModifiedError:
                # A retry attached new provenance after our read; the reconciler
                # must observe it before this shared object can be deleted.
                log.info("retaining concurrently updated outbox %s", n)
            except Exception as e:  # noqa: BLE001 — one bad delete must not wedge the flush
                log.warning("outbox delete failed for %s: %s", n, e)

    def quarantine_outbox(self, names, *, reason: str) -> int:
        """Move outbox blobs OFF the retry path, preserving every byte.

        A bucket the packager can never publish (e.g. a producer emitting bursts
        whose sample ranges overlap) otherwise livelocks the archiver: the flush
        fails, the outbox is retained, stale-outbox reconciliation re-buckets the
        same bursts, and that loop starves every healthy device of flush passes.

        Quarantining copies each blob under ``<outbox_prefix>-quarantine/`` and
        only then deletes the original, so a crash mid-move leaves a duplicate,
        never a hole. The audio stays fully recoverable for reprocessing once the
        producer defect is fixed -- this is a move, never a delete.
        """
        if not names or self._svc is None:
            return 0
        container = self._svc.get_container_client(self._cfg.container)
        src_prefix = f"{self._cfg.outbox_prefix}/"
        dst_prefix = f"{self._cfg.outbox_prefix}-quarantine/"
        moved = 0
        absent = 0
        for n in names:
            try:
                src = container.get_blob_client(n)
                props = src.get_blob_properties()
                rel = n[len(src_prefix):] if n.startswith(src_prefix) else n
                metadata = dict(getattr(props, "metadata", None) or {})
                metadata["quarantine_reason"] = reason[:1024]
                container.get_blob_client(f"{dst_prefix}{rel}").upload_blob(
                    src.download_blob().readall(), overwrite=True, metadata=metadata)
                src.delete_blob(
                    etag=getattr(props, "etag", None),
                    match_condition=MatchConditions.IfNotModified,
                )
                moved += 1
            except ResourceNotFoundError:
                # Already gone -- a peer replica or an earlier pass moved it. The
                # POSTCONDITION this function promises (the blob is off the retry
                # path) holds either way, so this is success, not failure. Counting
                # it as failure made two replicas racing the same blob log
                # "quarantine failed" for audio that was in fact safely preserved.
                absent += 1
            except Exception as e:  # noqa: BLE001 -- quarantine is best-effort cleanup
                log.warning("outbox quarantine failed for %s: %s", n, e)
        if moved or absent:
            log.critical(
                "quarantined %d outbox blobs under %s (%d already moved by a peer): %s",
                moved, dst_prefix, absent, reason)
        return moved + absent

    def durable_outbox_msg_ids(
        self, *, stream_key: str, msg_ids, default_stream: str,
    ) -> set[str]:
        """Return requested Redis ids that have a readable durable outbox blob.

        Blob listing already returns user metadata. Filter the complete listing
        by ``(src_stream,msg_id)`` first, then download only matching objects to
        prove their bytes are readable. This avoids the old reclaim proof path
        issuing one GET for every live outbox FLAC (tens of thousands at OWA
        traffic) while intake is blocked.
        """
        assert self._svc is not None, "connect() first"
        wanted = {m.decode() if isinstance(m, bytes) else str(m) for m in msg_ids}
        if not wanted:
            return set()
        found: set[str] = set()
        container = self._svc.get_container_client(self._cfg.container)
        for props in container.list_blobs(
            name_starts_with=f"{self._cfg.outbox_prefix}/", include=["metadata"]
        ):
            md = props.metadata or {}
            mids = self._outbox_msg_ids(md)
            src_stream = md.get("src_stream") or default_stream
            matching = mids & wanted
            if not matching or src_stream != stream_key:
                continue
            try:
                container.download_blob(props.name).readall()
            except ResourceNotFoundError:
                continue  # disappeared between LIST and GET; no durable proof
            found.update(matching)
            if found == wanted:
                break
        return found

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
                   "source_id": md.get("source_id", ""),
                   "source_ids": sorted(self._outbox_source_ids(md)) if md.get("source_id") else [],
                   "interval_key": md.get("interval_key", ""),
                   "pcm_sha256": md.get("pcm_sha256", ""),
                   "burst_id": md.get("burst_id", ""),
                   "epoch_start_sample": (int(md["epoch_start_sample"])
                                          if md.get("epoch_start_sample") else None),
                   "timebase_hz": (int(md["timebase_hz"])
                                   if md.get("timebase_hz") else None),
                   "last_modified": getattr(props, "last_modified", None)}

    def close(self) -> None:
        if self._svc is not None:
            self._svc.close()
            self._svc = None
