"""Fail-safe archival routing for trusted Redis provenance fields.

The Redis stream remains the universal durability path.  A Blob-derived entry
may bypass the stream outbox only when every migration interlock proves that
the immutable source is owned by the active Blob Finalizer.  Any missing,
unknown, or malformed value deliberately falls back to ``stream``.
"""

from __future__ import annotations

import re
from enum import Enum


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ArchiveRoute(str, Enum):
    STREAM = "stream"
    BLOB_SOURCE = "blob_source"
    NONE = "none"


def _immutable_source_id(value: str) -> bool:
    """Recognize ``account/container/blob@generation`` without accepting URLs.

    This is intentionally structural rather than Azure-name-specific: Blob
    names may contain nested paths and escaped characters.  Credentials and
    URL fragments are rejected so a SAS can never become Redis provenance.
    """

    if not value or len(value) > 2048:
        return False
    if any(ord(char) < 0x20 for char in value) or any(char.isspace() for char in value):
        return False
    if "://" in value or "?" in value or "#" in value:
        return False
    identity, separator, generation = value.rpartition("@")
    if not separator or not identity or not generation:
        return False
    account, separator, remainder = identity.partition("/")
    if not separator or not account:
        return False
    container, separator, blob_name = remainder.partition("/")
    return bool(separator and container and blob_name)


def archive_route(
    raw_mode: object,
    *,
    origin: str,
    source_alias: str,
    source_id: str,
    source_sha256: str,
    blob_source_skip_enabled: bool,
    blob_source_allowlist: frozenset[str],
    discard_origins: frozenset[str],
) -> ArchiveRoute:
    """Return the only safe action for one Redis entry.

    ``none`` is accepted solely for an origin already configured as an
    intentional discard source.  ``blob_source`` additionally requires the
    repository-owned rollout gate, an exact trusted alias allowlist match, an
    immutable Blob generation identity, and a content checksum.
    """

    mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else ""
    if mode == ArchiveRoute.NONE.value:
        return (
            ArchiveRoute.NONE
            if origin in discard_origins
            else ArchiveRoute.STREAM
        )
    if mode != ArchiveRoute.BLOB_SOURCE.value:
        return ArchiveRoute.STREAM
    if not blob_source_skip_enabled:
        return ArchiveRoute.STREAM
    if not source_alias or source_alias not in blob_source_allowlist:
        return ArchiveRoute.STREAM
    if not _immutable_source_id(source_id):
        return ArchiveRoute.STREAM
    if not _SHA256_RE.fullmatch(source_sha256.lower()):
        return ArchiveRoute.STREAM
    return ArchiveRoute.BLOB_SOURCE
