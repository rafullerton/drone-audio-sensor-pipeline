"""Verified retention of immutable Blob Finalizer source generations.

The recovery and quarantine containers are operational safety boundaries, not
reader-facing archives.  Objects are content addressed, uploaded without
overwrite, and then downloaded again to prove the bytes at rest.  This module
deliberately exposes no API for deleting retained objects.  A separately
configured delete-hold container is the short-lived safety net for landing
generations immediately before their generation-fenced deletion.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .models import DownloadedSource, SourceRef


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DELETE_HOLD_BLOB_RE = re.compile(
    r"^source/(?P<shard>[0-9a-f]{2})/(?P<identity>[0-9a-f]{64})/"
    r"(?P<digest>[0-9a-f]{64})/(?P<staging>[0-9a-f]{32})\.zip$"
)
_MIB = 1024 * 1024


class RecoveryError(RuntimeError):
    """Base class for restricted-source retention failures."""


class RecoveryConflict(RecoveryError):
    """A content-addressed destination contains unexpected bytes."""


class RecoveryVerificationError(RecoveryError):
    """The destination could not prove the expected checksum and length."""


class RecoverySafetyError(RecoveryError):
    """A destructive or archival transition lacked its explicit proof gate."""


@dataclass(frozen=True)
class RecoveryProof:
    """Checksum proof for one immutable restricted-container object."""

    container: str
    blob: str
    etag: str
    sha256: str
    bytes_verified: int
    purpose: str

    def __post_init__(self) -> None:
        if not self.container or not self.blob or not self.etag:
            raise ValueError("recovery container, blob, and ETag are required")
        if not _SHA256_RE.fullmatch(self.sha256):
            raise ValueError("recovery SHA-256 must be a lower-case digest")
        if self.bytes_verified < 0:
            raise ValueError("verified recovery byte count cannot be negative")
        if self.purpose not in {"recovery", "quarantine", "delete_hold"}:
            raise ValueError(f"unknown restricted-copy purpose: {self.purpose}")


@dataclass(frozen=True)
class LandingDeleteResult:
    """Outcome of a generation-fenced landing cleanup attempt."""

    deleted: bool
    already_absent: bool = False
    generation_changed: bool = False
    delete_hold_proof: RecoveryProof | None = None


def checksum_blob_name(sha256: str) -> str:
    """Return the stable, immutable path used in restricted containers."""

    digest = str(sha256).lower()
    if not _SHA256_RE.fullmatch(digest):
        raise ValueError("source SHA-256 must be a lower-case digest")
    return f"sha256/{digest[:2]}/{digest}.zip"


def delete_hold_blob_name(
    source: SourceRef, sha256: str, *, staging_id: str = ""
) -> str:
    """Return a fresh lifecycle-managed path for one landing generation.

    A unique base blob avoids creating immortal historical versions when the
    recovery account has versioning enabled. Every pre-delete attempt therefore
    gets its own seven-day lifecycle clock without overwriting an older hold.
    """

    digest = str(sha256).lower()
    if not _SHA256_RE.fullmatch(digest):
        raise ValueError("source SHA-256 must be a lower-case digest")
    identity = hashlib.sha256(source.source_id.encode("utf-8")).hexdigest()
    token = staging_id or uuid.uuid4().hex
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("delete-hold staging id must be 32 lower-case hex characters")
    return f"source/{identity[:2]}/{identity}/{digest}/{token}.zip"


def _property(value: Any, name: str, default: Any = "") -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _status_code(exc: BaseException) -> int | None:
    direct = getattr(exc, "status_code", None)
    if direct is not None:
        try:
            return int(direct)
        except (TypeError, ValueError):
            return None
    response = getattr(exc, "response", None)
    try:
        return int(getattr(response, "status_code"))
    except (AttributeError, TypeError, ValueError):
        return None


def _if_not_modified() -> Any:
    # Keep Azure optional for pure unit tests and offline tooling.
    try:
        from azure.core import MatchConditions

        return MatchConditions.IfNotModified
    except ImportError:  # pragma: no cover - production image has azure-core
        return "IfNotModified"


def _required_callback(name: str, callback: Callable[[], bool]) -> bool:
    if not callable(callback):
        raise TypeError(f"{name} must be a callable proof gate")
    return bool(callback())


class RecoveryStore:
    """Store and verify raw ZIPs in restricted operational containers.

    ``delete_landing`` is the only deletion operation.  Its keyword-only proof
    arguments intentionally make an unguarded delete impossible through this
    API. Recovery, quarantine, and delete-hold objects have no delete method.
    """

    def __init__(
        self,
        recovery_container: Any,
        *,
        recovery_container_name: str,
        quarantine_container: Any | None = None,
        quarantine_container_name: str = "",
        delete_hold_container: Any | None = None,
        delete_hold_container_name: str = "",
        max_verify_chunk_bytes: int = 32 * _MIB,
    ) -> None:
        if not recovery_container_name:
            raise ValueError("restricted recovery container name is required")
        if (quarantine_container is None) != (not quarantine_container_name):
            raise ValueError(
                "quarantine client and quarantine container name are required together"
            )
        if (delete_hold_container is None) != (not delete_hold_container_name):
            raise ValueError(
                "delete-hold client and delete-hold container name are required together"
            )
        if max_verify_chunk_bytes <= 0:
            raise ValueError("max verification chunk size must be positive")
        self._recovery = recovery_container
        self._recovery_name = recovery_container_name
        self._quarantine = quarantine_container
        self._quarantine_name = quarantine_container_name
        self._delete_hold = delete_hold_container
        self._delete_hold_name = delete_hold_container_name
        self._max_verify_chunk_bytes = max_verify_chunk_bytes

    def preserve(self, source: DownloadedSource) -> RecoveryProof:
        """Create or reuse a checksum-addressed full-fidelity recovery copy."""

        return self._store_verified(
            self._recovery, self._recovery_name, source, purpose="recovery"
        )

    def preserve_delete_hold(self, source: DownloadedSource) -> RecoveryProof:
        """Create and fully verify the short-lived copy for source deletion."""

        if self._delete_hold is None:
            raise RecoverySafetyError("no restricted delete-hold container configured")
        return self._store_verified(
            self._delete_hold,
            self._delete_hold_name,
            source,
            purpose="delete_hold",
            blob_name=delete_hold_blob_name(source.ref, source.sha256),
            retention="lifecycle-managed-delete-hold",
            extra_metadata={
                "source_identity_sha256": hashlib.sha256(
                    source.ref.source_id.encode("utf-8")
                ).hexdigest()
            },
        )

    def quarantine(self, source: DownloadedSource) -> RecoveryProof:
        """Create a verified quarantine copy; it is never age-deleted here."""

        if self._quarantine is None:
            raise RecoverySafetyError("no restricted quarantine container configured")
        return self._store_verified(
            self._quarantine,
            self._quarantine_name,
            source,
            purpose="quarantine",
        )

    def _store_verified(
        self,
        container: Any,
        container_name: str,
        source: DownloadedSource,
        *,
        purpose: str,
        blob_name: str = "",
        retention: str = "restricted-no-age-delete",
        overwrite: bool = False,
        extra_metadata: Mapping[str, str] | None = None,
    ) -> RecoveryProof:
        name = blob_name or checksum_blob_name(source.sha256)
        metadata = {
            "sha256": source.sha256,
            "bytes": str(source.size_bytes),
            "purpose": purpose,
            "retention": retention,
        }
        if extra_metadata:
            metadata.update(extra_metadata)
        try:
            original_position = source.file.tell()
            source.file.seek(original_position)
        except (AttributeError, OSError) as exc:
            raise RecoveryError("source spool must be seekable") from exc
        try:
            source.file.seek(0)
            try:
                container.upload_blob(
                    name=name,
                    data=source.file,
                    length=source.size_bytes,
                    overwrite=overwrite,
                    max_concurrency=1,
                    metadata=metadata,
                )
            except Exception as exc:  # Azure types stay outside the pure boundary.
                if overwrite or _status_code(exc) != 409:
                    raise
                # A retry or another worker may have created the immutable path.
                # Never overwrite it; the full re-read below decides if it is safe.
        finally:
            source.file.seek(original_position)

        return self._verify(
            container,
            container_name,
            name,
            source.sha256,
            source.size_bytes,
            purpose=purpose,
        )

    def _verify(
        self,
        container: Any,
        container_name: str,
        name: str,
        expected_sha256: str,
        expected_bytes: int,
        *,
        purpose: str,
        expected_etag: str = "",
    ) -> RecoveryProof:
        blob = container.get_blob_client(name)
        properties = blob.get_blob_properties()
        etag = str(_property(properties, "etag", "") or "")
        if not etag:
            raise RecoveryVerificationError("restricted destination returned no ETag")
        if expected_etag and etag != expected_etag:
            raise RecoveryConflict("restricted destination generation changed")

        declared_size = _property(properties, "size", None)
        if declared_size is None:
            declared_size = _property(properties, "content_length", None)
        if declared_size is not None and int(declared_size) != expected_bytes:
            raise RecoveryConflict(
                "restricted destination length differs from accepted source"
            )

        downloader = blob.download_blob(
            etag=etag,
            match_condition=_if_not_modified(),
            max_concurrency=1,
        )
        chunks = getattr(downloader, "chunks", None)
        if not callable(chunks):
            raise RecoveryVerificationError(
                "restricted destination does not expose streaming chunks()"
            )
        digest = hashlib.sha256()
        byte_count = 0
        for chunk in chunks():
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise RecoveryVerificationError(
                    "restricted destination yielded a non-bytes chunk"
                )
            if len(chunk) > self._max_verify_chunk_bytes:
                raise RecoveryVerificationError(
                    f"verification chunk {len(chunk)} exceeds configured bound "
                    f"{self._max_verify_chunk_bytes}"
                )
            byte_count += len(chunk)
            if byte_count > expected_bytes:
                raise RecoveryConflict(
                    "restricted destination is larger than accepted source"
                )
            digest.update(chunk)

        if byte_count != expected_bytes or digest.hexdigest() != expected_sha256:
            raise RecoveryConflict(
                "restricted destination checksum differs from accepted source"
            )
        return RecoveryProof(
            container=container_name,
            blob=name,
            etag=etag,
            sha256=expected_sha256,
            bytes_verified=byte_count,
            purpose=purpose,
        )

    def _reverify_proof(self, proof: RecoveryProof) -> RecoveryProof:
        if proof.purpose == "recovery":
            container, name = self._recovery, self._recovery_name
        elif proof.purpose == "quarantine":
            if self._quarantine is None:
                raise RecoverySafetyError("quarantine proof has no configured store")
            container, name = self._quarantine, self._quarantine_name
        else:
            if self._delete_hold is None:
                raise RecoverySafetyError("delete-hold proof has no configured store")
            container, name = self._delete_hold, self._delete_hold_name
        if proof.container != name:
            raise RecoverySafetyError("proof names a different restricted container")
        if proof.purpose == "delete_hold":
            match = _DELETE_HOLD_BLOB_RE.fullmatch(proof.blob)
            if (
                match is None
                or match.group("shard") != match.group("identity")[:2]
                or match.group("digest") != proof.sha256
            ):
                raise RecoverySafetyError(
                    "delete-hold proof is not generation/checksum addressed"
                )
        elif proof.blob != checksum_blob_name(proof.sha256):
            raise RecoverySafetyError("proof is not checksum-addressed")
        properties = container.get_blob_client(proof.blob).get_blob_properties()
        tier = str(_property(properties, "blob_tier", "") or "").lower()
        if tier == "archive":
            # Archive-tier bytes cannot be downloaded without rehydration. They
            # were fully re-streamed before tiering; Azure tier changes preserve
            # the Blob generation ETag. Reconcile that immutable proof plus the
            # service-reported length so optional landing cleanup remains safe.
            current_etag = str(_property(properties, "etag", "") or "")
            current_size = _property(properties, "size", None)
            if current_size is None:
                current_size = _property(properties, "content_length", None)
            if (
                proof.purpose != "recovery"
                or current_etag != proof.etag
                or current_size is None
                or int(current_size) != proof.bytes_verified
            ):
                raise RecoveryConflict("archived recovery object differs from proof")
            return proof
        return self._verify(
            container,
            name,
            proof.blob,
            proof.sha256,
            proof.bytes_verified,
            purpose=proof.purpose,
            expected_etag=proof.etag,
        )

    def tier_archive(
        self,
        proof: RecoveryProof,
        *,
        completion_allowed: Callable[[], bool],
    ) -> None:
        """Tier a recovery copy only after a durable completion gate passes."""

        if proof.purpose != "recovery":
            raise RecoverySafetyError("quarantine objects cannot be archive-tiered")
        if not _required_callback("completion_allowed", completion_allowed):
            raise RecoverySafetyError(
                "canonical publication and ledger completion are not proven"
            )
        # Azure Archive objects cannot be downloaded for checksum verification.
        # On a retry after a successful tier/crash, the already-durable proof,
        # unchanged ETag (tiering does not change it), content length, and tier
        # jointly fence the idempotent completion path.
        blob = self._recovery.get_blob_client(proof.blob)
        properties = blob.get_blob_properties()
        current_etag = str(_property(properties, "etag", "") or "")
        current_size = _property(properties, "size", None)
        if current_size is None:
            current_size = _property(properties, "content_length", None)
        current_tier = str(_property(properties, "blob_tier", "") or "")
        if current_tier.lower() == "archive":
            if (
                proof.container != self._recovery_name
                or proof.purpose != "recovery"
                or proof.blob != checksum_blob_name(proof.sha256)
                or current_etag != proof.etag
                or current_size is None
                or int(current_size) != proof.bytes_verified
            ):
                raise RecoveryConflict("archived recovery object differs from proof")
            return
        verified = self._reverify_proof(proof)
        blob = self._recovery.get_blob_client(verified.blob)
        blob.set_standard_blob_tier(
            "Archive",
            etag=verified.etag,
            match_condition=_if_not_modified(),
        )

    def delete_landing(
        self,
        landing_container: Any,
        source: SourceRef,
        *,
        source_sha256: str,
        source_size_bytes: int,
        recovery_proof: RecoveryProof,
        delete_hold_proof: RecoveryProof | None = None,
        completion_allowed: Callable[[], bool],
    ) -> LandingDeleteResult:
        """Conditionally delete exactly the accepted landing generation.

        The method has no unsafe defaults: callers must provide a matching raw
        recovery proof and a live callback that confirms durable canonical and
        ledger completion. When a delete-hold store is configured, callers
        must first persist the proof returned by ``preserve_delete_hold`` and
        supply it here. Both proofs are revalidated and the delete-hold bytes
        are fully re-read immediately before the generation-fenced deletion.
        An Archive-tier recovery copy is instead fenced by its previously
        verified ETag and byte length.
        """

        if recovery_proof.purpose != "recovery":
            raise RecoverySafetyError("a quarantine copy is not a recovery proof")
        if (
            recovery_proof.sha256 != source_sha256
            or recovery_proof.bytes_verified != source_size_bytes
        ):
            raise RecoverySafetyError("recovery proof does not match landing source")
        self._reverify_proof(recovery_proof)

        if self._delete_hold is not None:
            if delete_hold_proof is None:
                raise RecoverySafetyError(
                    "a verified delete-hold proof is required before landing deletion"
                )
            if (
                delete_hold_proof.purpose != "delete_hold"
                or delete_hold_proof.container != self._delete_hold_name
                or delete_hold_proof.sha256 != source_sha256
                or delete_hold_proof.bytes_verified != source_size_bytes
            ):
                raise RecoverySafetyError(
                    "delete-hold proof does not match landing source"
                )
            match = _DELETE_HOLD_BLOB_RE.fullmatch(delete_hold_proof.blob)
            expected_identity = hashlib.sha256(
                source.source_id.encode("utf-8")
            ).hexdigest()
            if (
                match is None
                or match.group("identity") != expected_identity
                or match.group("shard") != expected_identity[:2]
                or match.group("digest") != source_sha256
            ):
                raise RecoverySafetyError(
                    "delete-hold proof does not match landing source generation"
                )
            # The caller can durably persist the proof between hold creation
            # and this call. Re-reading it here keeps the destructive action
            # fenced even when the cleanup resumes after a process crash.
            self._reverify_proof(delete_hold_proof)
        elif delete_hold_proof is not None:
            raise RecoverySafetyError(
                "delete-hold proof has no configured restricted container"
            )

        # This callback may perform the lightweight mutable canonical/Cosmos
        # refence. Keep it immediately adjacent to the destructive request:
        # recovery and hold checksum rereads can take minutes for a large ZIP.
        if not _required_callback("completion_allowed", completion_allowed):
            raise RecoverySafetyError(
                "canonical publication and ledger completion are not proven"
            )

        # Azure rejects an If-Match conditional together with versionId on the
        # current generation: 409 OperationNotAllowedOnRootBlob. You may either
        # conditionally delete the base blob, or delete one specific version —
        # never both. Sending both blocked every cleanup attempt.
        #
        # These are therefore mutually exclusive, matching the identity rule in
        # models.generation (canonical_etag(etag) or version_id): the ETag owns
        # the generation identity, and versionId is the fallback addressing mode
        # only when no ETag exists. Fencing is preserved either way —
        #   etag path      : If-Match deletes only if the name still resolves to
        #                    exactly this generation; a replacement yields 412,
        #                    which the caller already maps to generation_changed.
        #   version_id path: names one immutable generation outright.
        kwargs: dict[str, Any] = {}
        if source.etag:
            kwargs.update(etag=source.etag, match_condition=_if_not_modified())
        elif source.version_id:
            kwargs["version_id"] = source.version_id
        try:
            landing_container.delete_blob(source.name, **kwargs)
            return LandingDeleteResult(
                deleted=True, delete_hold_proof=delete_hold_proof
            )
        except Exception as exc:  # Preserve replacements; support idempotent retry.
            status = _status_code(exc)
            if status == 404:
                return LandingDeleteResult(
                    deleted=False,
                    already_absent=True,
                    delete_hold_proof=delete_hold_proof,
                )
            if status == 412:
                return LandingDeleteResult(
                    deleted=False,
                    generation_changed=True,
                    delete_hold_proof=delete_hold_proof,
                )
            raise
