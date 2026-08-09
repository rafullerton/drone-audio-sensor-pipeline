"""Verified retention of immutable Blob Finalizer source generations.

The recovery and quarantine containers are operational safety boundaries, not
reader-facing archives.  Objects are content addressed, uploaded without
overwrite, and then downloaded again to prove the bytes at rest.  This module
deliberately exposes no API for deleting either retained container.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .models import DownloadedSource, SourceRef


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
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
        if self.purpose not in {"recovery", "quarantine"}:
            raise ValueError(f"unknown restricted-copy purpose: {self.purpose}")


@dataclass(frozen=True)
class LandingDeleteResult:
    """Outcome of a generation-fenced landing cleanup attempt."""

    deleted: bool
    already_absent: bool = False
    generation_changed: bool = False


def checksum_blob_name(sha256: str) -> str:
    """Return the stable, immutable path used in restricted containers."""

    digest = str(sha256).lower()
    if not _SHA256_RE.fullmatch(digest):
        raise ValueError("source SHA-256 must be a lower-case digest")
    return f"sha256/{digest[:2]}/{digest}.zip"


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
    """Store and verify raw ZIPs in restricted recovery/quarantine containers.

    ``delete_landing`` is the only deletion operation.  Its keyword-only proof
    arguments intentionally make an unguarded delete impossible through this
    API.  Recovery and quarantine objects themselves have no delete method.
    """

    def __init__(
        self,
        recovery_container: Any,
        *,
        recovery_container_name: str,
        quarantine_container: Any | None = None,
        quarantine_container_name: str = "",
        max_verify_chunk_bytes: int = 32 * _MIB,
    ) -> None:
        if not recovery_container_name:
            raise ValueError("restricted recovery container name is required")
        if (quarantine_container is None) != (not quarantine_container_name):
            raise ValueError(
                "quarantine client and quarantine container name are required together"
            )
        if max_verify_chunk_bytes <= 0:
            raise ValueError("max verification chunk size must be positive")
        self._recovery = recovery_container
        self._recovery_name = recovery_container_name
        self._quarantine = quarantine_container
        self._quarantine_name = quarantine_container_name
        self._max_verify_chunk_bytes = max_verify_chunk_bytes

    def preserve(self, source: DownloadedSource) -> RecoveryProof:
        """Create or reuse a checksum-addressed full-fidelity recovery copy."""

        return self._store_verified(
            self._recovery, self._recovery_name, source, purpose="recovery"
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
    ) -> RecoveryProof:
        name = checksum_blob_name(source.sha256)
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
                    overwrite=False,
                    max_concurrency=1,
                    metadata={
                        "sha256": source.sha256,
                        "bytes": str(source.size_bytes),
                        "purpose": purpose,
                        "retention": "restricted-no-age-delete",
                    },
                )
            except Exception as exc:  # Azure types stay outside the pure boundary.
                if _status_code(exc) != 409:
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
        else:
            if self._quarantine is None:
                raise RecoverySafetyError("quarantine proof has no configured store")
            container, name = self._quarantine, self._quarantine_name
        if proof.container != name:
            raise RecoverySafetyError("proof names a different restricted container")
        if proof.blob != checksum_blob_name(proof.sha256):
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
        completion_allowed: Callable[[], bool],
    ) -> LandingDeleteResult:
        """Conditionally delete exactly the accepted landing generation.

        The method has no unsafe defaults: callers must provide a matching raw
        recovery proof and a live callback that confirms durable canonical and
        ledger completion. The recovery copy is re-read immediately before the
        generation-fenced landing delete while online; an already-Archive copy
        is instead fenced by its previously verified ETag and byte length.
        """

        if not _required_callback("completion_allowed", completion_allowed):
            raise RecoverySafetyError(
                "canonical publication and ledger completion are not proven"
            )
        if recovery_proof.purpose != "recovery":
            raise RecoverySafetyError("a quarantine copy is not a recovery proof")
        if (
            recovery_proof.sha256 != source_sha256
            or recovery_proof.bytes_verified != source_size_bytes
        ):
            raise RecoverySafetyError("recovery proof does not match landing source")
        self._reverify_proof(recovery_proof)

        kwargs: dict[str, Any] = {}
        if source.etag:
            kwargs.update(etag=source.etag, match_condition=_if_not_modified())
        if source.version_id:
            kwargs["version_id"] = source.version_id
        try:
            landing_container.delete_blob(source.name, **kwargs)
            return LandingDeleteResult(deleted=True)
        except Exception as exc:  # Preserve replacements; support idempotent retry.
            status = _status_code(exc)
            if status == 404:
                return LandingDeleteResult(deleted=False, already_absent=True)
            if status == 412:
                return LandingDeleteResult(deleted=False, generation_changed=True)
            raise
