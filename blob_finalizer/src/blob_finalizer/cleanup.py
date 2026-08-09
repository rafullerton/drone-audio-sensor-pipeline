"""Fail-closed proof that an immutable landing ZIP is safe to clean up.

The source ledger proves that publication once completed.  That is not enough
to delete a landing object: a canonical hour can be superseded later, its
stable Cosmos row can drift, or its embedded/online SoH can disappear.  This
module re-reads every *current* canonical pair and secondary record, then
decodes the immutable ZIP and proves its retained PCM is still present at the
same sample-aligned time range.  It is deliberately read-only; recovery-copy
creation, durable receipt writes, and generation-fenced source deletion live at
separate boundaries.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from typing import Any, Mapping, Protocol

import numpy as np
import soundfile as sf

from .config import SourceConfig
from .ledger import HourDisposition, SourceLedger, canonical_source_key
from .models import AudioInterval, DownloadedSource
from .source import GovMetadataResolver, open_packet


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HOUR_RE = re.compile(
    r"^(?P<year>\d{4})/(?P<month>\d{2})/(?P<day>\d{2})/"
    r"(?P<hour>\d{2})$"
)
_QUARTER_RE = re.compile(
    r"^(?P<year>\d{4})/(?P<month>\d{2})/(?P<day>\d{2})/"
    r"(?P<hour>\d{2})-(?P<minute>00|15|30|45)00$"
)


class CanonicalCleanupVerificationError(RuntimeError):
    """The source does not currently meet every destructive-cleanup gate."""


class CanonicalCleanupPermanentlyIneligible(CanonicalCleanupVerificationError):
    """An immutable completed-source disposition forbids automatic cleanup.

    Callers may durably mark this source ineligible and stop retrying, but must
    retain its landing ZIP.  Transient Blob/Cosmos reads and mutable canonical
    proof failures intentionally use the base verification error instead.
    """


class CleanupPublisher(Protocol):
    """Strict, read-only view exposed by :class:`ArchivePublisher`."""

    def manifest_path_for_identity(
        self, *, origin: str, device_id: str, hour_key: str
    ) -> str: ...

    def read_current_hour(
        self, *, origin: str, device_id: str, hour_key: str
    ) -> tuple[bytes, dict] | None: ...

    def is_current_commit(
        self,
        *,
        origin: str,
        device_id: str,
        hour_key: str,
        transaction_id: str,
    ) -> bool: ...

    def read_catalog_entry(self, device_id: str, catalog_id_path: str) -> dict: ...

    def read_soh_history_record(self, device_id: str, record_id: str) -> dict: ...


class CleanupVoiceClassifier(Protocol):
    """The exact voice policy used while the source was finalized."""

    def score(self, pcm16: np.ndarray, sample_rate: int) -> Any: ...


@dataclass(frozen=True)
class CanonicalHourCleanupProof:
    """Bounded evidence for one current canonical partition."""

    device_id: str
    origin: str
    hour_key: str
    transaction_id: str
    audio_sha256: str
    manifest_sha256: str
    archive_pcm_sha256: str
    manifest_path: str
    catalog_id_path: str
    catalog_etag: str
    catalog_document_sha256: str
    retained_intervals: int
    retained_samples: int
    retained_identities_sha256: str
    voice_omitted_intervals: int
    voice_omitted_samples: int
    voice_omitted_identities_sha256: str
    soh_record_count: int


@dataclass(frozen=True)
class CanonicalCleanupProof:
    """Compact immutable receipt input; no per-interval PCM is retained."""

    source_key: str
    source_id: str
    source_sha256: str
    source_size_bytes: int
    source_intervals: int
    retained_intervals: int
    voice_omitted_intervals: int
    soh_record_ids: tuple[str, ...]
    soh_documents_sha256: str
    coverage_sha256: str
    hours: tuple[CanonicalHourCleanupProof, ...]
    evidence_sha256: str
    schema_version: int = 1

    def as_document(self) -> dict:
        """Return JSON-safe durable evidence for a ledger cleanup receipt."""

        return asdict(self)


@dataclass(frozen=True)
class _ManifestSegment:
    captured_ms: int
    samples: int
    pcm_offset: int

    def time_range(self, sample_rate: int) -> tuple[Fraction, Fraction]:
        start = Fraction(self.captured_ms, 1000)
        return start, start + Fraction(self.samples, sample_rate)


@dataclass(frozen=True)
class _CatalogSnapshot:
    etag: str
    document_sha256: str
    document_id: str
    device_id: str
    origin: str
    hour_key: str
    blob_path: str
    catalog_id_path: str
    transaction_id: str
    size_bytes: int
    sample_rate: int
    burst_count: int
    first_captured_ms: int
    last_captured_ms: int


@dataclass(frozen=True)
class _HourSeed:
    device_id: str
    origin: str
    hour_key: str
    transaction_id: str
    audio_sha256: str
    manifest_sha256: str
    archive_pcm_sha256: str
    sample_rate: int
    manifest_path: str
    catalog_id_path: str
    catalog: _CatalogSnapshot
    soh_record_count: int
    embedded_soh_ids: frozenset[str]
    embedded_soh_documents: tuple[tuple[str, str], ...]


@dataclass
class _ArchiveView:
    seed: _HourSeed
    pcm: np.ndarray
    segments: tuple[_ManifestSegment, ...]

    @property
    def retained_bytes(self) -> int:
        return int(self.pcm.nbytes)


@dataclass
class _Coverage:
    observed_intervals: int = 0
    observed_samples: int = 0
    retained_intervals: int = 0
    retained_samples: int = 0
    omitted_intervals: int = 0
    omitted_samples: int = 0
    retained_identities: list[str] = field(default_factory=list)
    omitted_identities: list[str] = field(default_factory=list)


def _fail(message: str) -> None:
    raise CanonicalCleanupVerificationError(message)


def _required_int(value: Any, label: str, *, minimum: int = 0) -> int:
    if type(value) is not int:
        _fail(f"{label} must be an integer")
    if value < minimum:
        _fail(f"{label} must be at least {minimum}")
    return value


def _required_sha256(value: Any, label: str) -> str:
    result = str(value or "").lower()
    if not _SHA256_RE.fullmatch(result):
        _fail(f"{label} must be a lowercase SHA-256 digest")
    return result


def _canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    except (TypeError, ValueError) as exc:
        raise CanonicalCleanupVerificationError(
            "cleanup evidence contains a non-JSON value"
        ) from exc


def _document_digest(document: Mapping[str, Any]) -> str:
    clean = {
        key: value for key, value in document.items() if not str(key).startswith("_")
    }
    return hashlib.sha256(_canonical_json(clean)).hexdigest()


def _identity_digest(values: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(values)).encode()).hexdigest()


def _partition_range(hour_key: str) -> tuple[int, int]:
    match = _HOUR_RE.fullmatch(hour_key)
    seconds = 3600
    minute = 0
    if match is None:
        match = _QUARTER_RE.fullmatch(hour_key)
        seconds = 900
        if match is None:
            _fail(f"unsupported canonical archive key: {hour_key!r}")
        minute = int(match.group("minute"))
    try:
        start = datetime(
            int(match.group("year")),
            int(match.group("month")),
            int(match.group("day")),
            int(match.group("hour")),
            minute,
            tzinfo=timezone.utc,
        )
    except ValueError as exc:
        raise CanonicalCleanupVerificationError(
            f"invalid canonical archive key: {hour_key!r}"
        ) from exc
    start_ms = int(start.timestamp() * 1000)
    end_ms = int((start + timedelta(seconds=seconds)).timestamp() * 1000)
    return start_ms, end_ms


def _source_range(interval: AudioInterval) -> tuple[Fraction, Fraction]:
    if interval.captured_ms is None or interval.sample_rate <= 0:
        _fail(f"source interval has no exact timebase: {interval.event_id}")
    start = Fraction(interval.captured_ms, 1000)
    return start, start + Fraction(interval.sample_count, interval.sample_rate)


class CanonicalCleanupVerifier:
    """Re-prove every canonical/SoH/catalog prerequisite before deletion."""

    def __init__(
        self,
        *,
        ledger: SourceLedger,
        source_config: SourceConfig,
        resolver: GovMetadataResolver,
        publisher: CleanupPublisher,
        voice: CleanupVoiceClassifier,
        voice_threshold: float,
    ) -> None:
        if not 0 <= voice_threshold <= 1:
            raise ValueError("cleanup voice threshold must be between zero and one")
        self._ledger = ledger
        self._source_config = source_config
        self._resolver = resolver
        self._publisher = publisher
        self._voice = voice
        self._voice_threshold = float(voice_threshold)

    def verify(
        self, source: DownloadedSource, source_key: str
    ) -> CanonicalCleanupProof:
        """Return immutable cleanup evidence, or raise without mutating anything."""

        try:
            return self._verify(source, source_key)
        except CanonicalCleanupVerificationError:
            raise
        except Exception as exc:  # noqa: BLE001 -- every dependency fails closed
            raise CanonicalCleanupVerificationError(
                f"canonical cleanup verification failed: {exc}"
            ) from exc
        finally:
            # Recovery-copy verification may reuse the same seekable source.
            source.file.seek(0)

    def refence(self, proof: CanonicalCleanupProof | Mapping[str, Any]) -> bool:
        """Recheck the small mutable pointers immediately before source delete.

        The full verification decodes source and canonical PCM and may be
        followed by multi-gigabyte recovery-copy reads.  It is therefore not a
        sufficient delete-time freshness fence on its own.  This lightweight
        pass rechecks the exact catalog documents and source SoH aggregate from
        that proof, then observes every stable manifest transaction last.
        """

        try:
            self._refence(proof)
            return True
        except CanonicalCleanupVerificationError:
            raise
        except Exception as exc:  # noqa: BLE001 -- every dependency fails closed
            raise CanonicalCleanupVerificationError(
                f"canonical cleanup refence failed: {exc}"
            ) from exc

    def _refence(self, proof: CanonicalCleanupProof | Mapping[str, Any]) -> None:
        if isinstance(proof, CanonicalCleanupProof):
            raw_hours: list[Mapping[str, Any]] = [
                asdict(hour) for hour in proof.hours
            ]
            raw_soh_ids: Any = proof.soh_record_ids
            expected_soh_digest = proof.soh_documents_sha256
        elif isinstance(proof, Mapping):
            raw_hours_value = proof.get("current_hours")
            if not isinstance(raw_hours_value, list):
                _fail("persisted cleanup proof has no current canonical hours")
            raw_hours = raw_hours_value
            raw_soh_ids = proof.get("soh_record_ids")
            expected_soh_digest = proof.get("soh_documents_sha256")
        else:
            _fail("cleanup refence requires a canonical cleanup proof")

        if not raw_hours or any(not isinstance(hour, Mapping) for hour in raw_hours):
            _fail("cleanup refence requires current canonical hour documents")
        if (
            not isinstance(raw_soh_ids, (list, tuple))
            or not raw_soh_ids
            or any(not isinstance(value, str) or not value.strip() for value in raw_soh_ids)
        ):
            _fail("cleanup refence requires nonempty source SOH identities")
        soh_ids = tuple(sorted(value.strip() for value in raw_soh_ids))
        expected_soh_digest = _required_sha256(
            expected_soh_digest, "cleanup SOH document aggregate"
        )

        normalized_hours: list[dict[str, str]] = []
        identities: set[tuple[str, str, str]] = set()
        for raw in raw_hours:
            hour = {
                "origin": str(raw.get("origin") or ""),
                "device_id": str(raw.get("device_id") or ""),
                "hour_key": str(raw.get("hour_key") or ""),
                "transaction_id": _required_sha256(
                    raw.get("transaction_id"), "cleanup transaction_id"
                ),
                "catalog_id_path": str(raw.get("catalog_id_path") or ""),
                "catalog_etag": str(raw.get("catalog_etag") or ""),
                "catalog_document_sha256": _required_sha256(
                    raw.get("catalog_document_sha256"),
                    "cleanup catalog document digest",
                ),
            }
            if any(
                not hour[field]
                for field in (
                    "origin",
                    "device_id",
                    "hour_key",
                    "catalog_id_path",
                    "catalog_etag",
                )
            ):
                _fail("cleanup refence hour identity is incomplete")
            identity = (hour["origin"], hour["device_id"], hour["hour_key"])
            if identity in identities:
                _fail("cleanup refence contains duplicate canonical hours")
            identities.add(identity)
            normalized_hours.append(hour)

        # Read the mutable secondary documents first. The stable manifest
        # transaction is observed last so a catalog row from an older commit
        # cannot be paired with a newer pointer during this pass.
        for hour in normalized_hours:
            catalog = self._publisher.read_catalog_entry(
                hour["device_id"], hour["catalog_id_path"]
            )
            if (
                str(catalog.get("_etag") or "") != hour["catalog_etag"]
                or _document_digest(catalog)
                != hour["catalog_document_sha256"]
            ):
                _fail(
                    "audio catalog row changed after full cleanup verification: "
                    f"{hour['device_id']}/{hour['hour_key']}"
                )

        _ids, _snapshots, current_soh_digest = self._read_soh_ids(soh_ids)
        if current_soh_digest != expected_soh_digest:
            _fail("source SOH documents changed after full cleanup verification")

        for hour in normalized_hours:
            if not self._publisher.is_current_commit(
                origin=hour["origin"],
                device_id=hour["device_id"],
                hour_key=hour["hour_key"],
                transaction_id=hour["transaction_id"],
            ):
                _fail(
                    "canonical manifest was superseded after full cleanup "
                    f"verification: {hour['device_id']}/{hour['hour_key']}"
                )

    def _verify(
        self, source: DownloadedSource, source_key: str
    ) -> CanonicalCleanupProof:
        summary = self._ledger.require(source_key)
        reconciliation = self._ledger.reconciliation(source_key)
        hour_docs = self._validate_ledger(source, source_key, summary, reconciliation)
        hour_ranges = {
            identity: _partition_range(identity[1]) for identity in hour_docs
        }

        soh_ids, soh_snapshots, soh_documents_sha256 = self._read_source_soh(
            summary
        )
        accepted_ms = _required_int(summary.get("created_ms"), "source created_ms")
        seeds: dict[tuple[str, str], _HourSeed] = {}
        cache: OrderedDict[tuple[str, str], _ArchiveView] = OrderedDict()
        cache_bytes = 0
        coverage = {identity: _Coverage() for identity in hour_docs}
        coverage_hash = hashlib.sha256()
        source_intervals = 0

        with open_packet(
            source,
            self._resolver,
            self._source_config,
            now_ms=accepted_ms,
        ) as packet:
            origin = packet.descriptor.metadata.origin
            observed_identities = {identity: [] for identity in hour_docs}
            for interval in packet.iter_intervals():
                source_intervals += 1
                identity = self._partition_for_interval(
                    interval, hour_docs, hour_ranges
                )
                observed_identities[identity].append(interval.event_id)
                view = cache.get(identity)
                if view is None:
                    view = self._load_hour(
                        origin=origin,
                        hour_doc=hour_docs[identity],
                        previous=seeds.get(identity),
                    )
                    if view.retained_bytes > self._source_config.max_hour_working_set_bytes:
                        _fail(
                            "current canonical PCM exceeds cleanup working-set limit: "
                            f"{identity[0]}/{identity[1]}"
                        )
                    while (
                        cache
                        and cache_bytes + view.retained_bytes
                        > self._source_config.max_hour_working_set_bytes
                    ):
                        _old_identity, old = cache.popitem(last=False)
                        cache_bytes -= old.retained_bytes
                    cache[identity] = view
                    cache_bytes += view.retained_bytes
                    seeds.setdefault(identity, view.seed)
                else:
                    cache.move_to_end(identity)

                matched = self._match_interval(interval, view)
                values = coverage[identity]
                values.observed_intervals += 1
                values.observed_samples += interval.sample_count
                if matched is None:
                    voice_score = self._voice_score(interval)
                    if voice_score < self._voice_threshold:
                        _fail(
                            "source interval is absent from current canonical audio "
                            "but does not meet the voice-omission threshold: "
                            f"{interval.event_id} ({voice_score:.6f} < "
                            f"{self._voice_threshold:.6f})"
                        )
                    values.omitted_intervals += 1
                    values.omitted_samples += interval.sample_count
                    values.omitted_identities.append(interval.event_id)
                    status = "voice_omitted"
                    segment_index = None
                    segment_offset = None
                else:
                    segment_index, segment_offset = matched
                    values.retained_intervals += 1
                    values.retained_samples += interval.sample_count
                    values.retained_identities.append(interval.event_id)
                    status = "retained"
                coverage_hash.update(_canonical_json({
                    "device_id": identity[0],
                    "hour_key": identity[1],
                    "event_id": interval.event_id,
                    "pcm_sha256": interval.pcm_sha256,
                    "samples": interval.sample_count,
                    "status": status,
                    "transaction_id": view.seed.transaction_id,
                    "segment_index": segment_index,
                    "segment_offset": segment_offset,
                }))
                coverage_hash.update(b"\n")

        self._validate_coverage(hour_docs, observed_identities, coverage)
        if set(seeds) != set(hour_docs):
            _fail("not every committed hour was reached while decoding the source")
        embedded_ids = frozenset(
            record_id
            for seed in seeds.values()
            for record_id in seed.embedded_soh_ids
        )
        missing_embedded = set(soh_ids) - embedded_ids
        if missing_embedded:
            _fail(
                "source SOH records are not embedded in the involved manifests: "
                f"{sorted(missing_embedded)}"
            )
        embedded_documents: dict[str, set[str]] = {}
        for seed in seeds.values():
            for record_id, digest in seed.embedded_soh_documents:
                embedded_documents.setdefault(record_id, set()).add(digest)
        for record_id in soh_ids:
            expected_digest = soh_snapshots[record_id][2]
            observed = embedded_documents.get(record_id, set())
            if observed != {expected_digest}:
                _fail(
                    "source SOH content differs between Cosmos and the current "
                    f"canonical manifest: {record_id}"
                )

        self._end_fence(seeds, soh_snapshots)
        final_summary = self._ledger.require(source_key)
        for field in (
            "state",
            "source_sha256",
            "source_size_bytes",
            "recovery_verified",
            "soh_disposition",
            "soh_history_record_ids",
        ):
            if final_summary.get(field) != summary.get(field):
                _fail(f"source ledger changed during cleanup verification: {field}")

        hour_proofs = tuple(
            CanonicalHourCleanupProof(
                device_id=identity[0],
                origin=seeds[identity].origin,
                hour_key=identity[1],
                transaction_id=seeds[identity].transaction_id,
                audio_sha256=seeds[identity].audio_sha256,
                manifest_sha256=seeds[identity].manifest_sha256,
                archive_pcm_sha256=seeds[identity].archive_pcm_sha256,
                manifest_path=seeds[identity].manifest_path,
                catalog_id_path=seeds[identity].catalog_id_path,
                catalog_etag=seeds[identity].catalog.etag,
                catalog_document_sha256=(
                    seeds[identity].catalog.document_sha256
                ),
                retained_intervals=coverage[identity].retained_intervals,
                retained_samples=coverage[identity].retained_samples,
                retained_identities_sha256=_identity_digest(
                    coverage[identity].retained_identities
                ),
                voice_omitted_intervals=coverage[identity].omitted_intervals,
                voice_omitted_samples=coverage[identity].omitted_samples,
                voice_omitted_identities_sha256=_identity_digest(
                    coverage[identity].omitted_identities
                ),
                soh_record_count=seeds[identity].soh_record_count,
            )
            for identity in sorted(hour_docs)
        )
        retained_intervals = sum(value.retained_intervals for value in coverage.values())
        omitted_intervals = sum(value.omitted_intervals for value in coverage.values())
        core = {
            "schema_version": 1,
            "source_key": source_key,
            "source_id": source.source_id,
            "source_sha256": source.sha256,
            "source_size_bytes": source.size_bytes,
            "source_intervals": source_intervals,
            "retained_intervals": retained_intervals,
            "voice_omitted_intervals": omitted_intervals,
            "soh_record_ids": list(soh_ids),
            "soh_documents_sha256": soh_documents_sha256,
            "coverage_sha256": coverage_hash.hexdigest(),
            "hours": [asdict(proof) for proof in hour_proofs],
        }
        return CanonicalCleanupProof(
            source_key=source_key,
            source_id=source.source_id,
            source_sha256=source.sha256,
            source_size_bytes=source.size_bytes,
            source_intervals=source_intervals,
            retained_intervals=retained_intervals,
            voice_omitted_intervals=omitted_intervals,
            soh_record_ids=soh_ids,
            soh_documents_sha256=soh_documents_sha256,
            coverage_sha256=coverage_hash.hexdigest(),
            hours=hour_proofs,
            evidence_sha256=hashlib.sha256(_canonical_json(core)).hexdigest(),
        )

    @staticmethod
    def _validate_ledger(
        source: DownloadedSource,
        source_key: str,
        summary: Mapping[str, Any],
        reconciliation: Mapping[str, Any],
    ) -> dict[tuple[str, str], dict]:
        if summary.get("state") != "raw_archived":
            _fail("source state must be exactly raw_archived")
        if summary.get("recovery_verified") is not True:
            _fail("source recovery copy is not checksum-verified")
        expected_source_key = canonical_source_key(
            source.ref.account,
            source.ref.container,
            source.ref.name,
            source.ref.generation,
        )
        if source_key != expected_source_key or summary.get("source_key") != source_key:
            _fail("source key does not match the immutable downloaded generation")
        source_identity = (
            summary.get("account"),
            summary.get("container"),
            summary.get("blob_name"),
            summary.get("immutable_version"),
        )
        if source_identity != (
            source.ref.account,
            source.ref.container,
            source.ref.name,
            source.ref.generation,
        ):
            _fail("ledger identity does not match the downloaded source")
        if summary.get("source_sha256") != source.sha256:
            _fail("ledger SHA-256 does not match the downloaded source")
        if summary.get("source_size_bytes") != source.size_bytes:
            _fail("ledger byte length does not match the downloaded source")
        if reconciliation.get("state") != "raw_archived":
            _fail("reconciliation is not for a raw_archived source")
        if reconciliation.get("decode_verified") is not True:
            _fail("source decode proof is missing")
        expected_hours = _required_int(
            summary.get("expected_hours"), "expected_hours", minimum=1
        )
        if _required_int(summary.get("committed_hours"), "committed_hours") != expected_hours:
            _fail("not every expected hour has a durable disposition")
        raw_hours = reconciliation.get("hours")
        if not isinstance(raw_hours, list) or len(raw_hours) != expected_hours:
            _fail("hour documents do not match the expected hour count")
        if reconciliation.get("hour_documents") != expected_hours:
            _fail("reconciliation hour count is inconsistent")
        expected_proofs = summary.get("expected_hour_proofs")
        decoded_proofs = summary.get("decoded_hour_proofs")
        if (
            not isinstance(expected_proofs, list)
            or decoded_proofs != expected_proofs
            or reconciliation.get("decoded_hour_proofs") != expected_proofs
        ):
            _fail("descriptor and decoded hour proofs do not agree")
        proof_by_identity = {
            str(proof.get("identity") or ""): proof
            for proof in expected_proofs
            if isinstance(proof, Mapping)
        }
        if len(proof_by_identity) != expected_hours or "" in proof_by_identity:
            _fail("expected hour identities are missing or duplicated")

        result: dict[tuple[str, str], dict] = {}
        for raw in raw_hours:
            if not isinstance(raw, Mapping):
                _fail("hour disposition is not a document")
            if raw.get("disposition") == "policy_omitted":
                raise CanonicalCleanupPermanentlyIneligible(
                    "every cleanup hour must be committed; policy_omitted is not deletable"
                )
            if raw.get("disposition") != "committed":
                _fail(f"invalid hour disposition: {raw.get('disposition')!r}")
            if raw.get("summary_counted") is not True:
                _fail("hour disposition was not atomically counted in the summary")
            try:
                disposition = HourDisposition(**{
                    field: raw[field] for field in HourDisposition.__dataclass_fields__
                })
                disposition.validate()
            except Exception as exc:  # noqa: BLE001 -- malformed durable document
                raise CanonicalCleanupVerificationError(
                    f"invalid committed hour disposition: {raw.get('identity')!r}"
                ) from exc
            identity = (disposition.device_id, disposition.hour_key)
            if identity in result:
                _fail(f"duplicate hour disposition: {identity[0]}/{identity[1]}")
            identity_text = f"{identity[0]}/{identity[1]}"
            if raw.get("identity") != identity_text:
                _fail(f"hour disposition identity is inconsistent: {identity_text}")
            proof = proof_by_identity.get(identity_text)
            if proof is None:
                _fail(f"hour disposition was not expected: {identity_text}")
            comparable = {
                "identity": identity_text,
                "device_id": disposition.device_id,
                "hour_key": disposition.hour_key,
                "expected_intervals": disposition.expected_intervals,
                "expected_samples": disposition.expected_samples,
                "interval_identities_sha256": disposition.interval_identities_sha256,
            }
            if dict(proof) != comparable:
                _fail(f"hour disposition differs from its decode proof: {identity_text}")
            result[identity] = dict(raw)
        if set(proof_by_identity) != {
            f"{device_id}/{hour_key}" for device_id, hour_key in result
        }:
            _fail("expected and committed hour identities differ")
        return result

    def _read_source_soh(
        self, summary: Mapping[str, Any]
    ) -> tuple[tuple[str, ...], dict[str, tuple[str, str, str]], str]:
        if summary.get("soh_history_committed") is not True:
            _fail("source SOH history is not committed")
        if summary.get("soh_disposition") != "written":
            raise CanonicalCleanupPermanentlyIneligible(
                "source SOH disposition must be exactly written"
            )
        raw_ids = summary.get("soh_history_record_ids")
        if (
            not isinstance(raw_ids, list)
            or not raw_ids
            or any(not isinstance(value, str) or not value.strip() for value in raw_ids)
        ):
            raise CanonicalCleanupPermanentlyIneligible(
                "source SOH record IDs must be a nonempty string list"
            )
        ids = tuple(sorted(value.strip() for value in raw_ids))
        if len(ids) != len(set(ids)):
            _fail("source SOH record IDs contain duplicates")
        return self._read_soh_ids(ids)

    def _read_soh_ids(
        self, ids: tuple[str, ...]
    ) -> tuple[tuple[str, ...], dict[str, tuple[str, str, str]], str]:
        if not ids or len(ids) != len(set(ids)):
            _fail("source SOH record IDs must be nonempty and unique")
        snapshots: dict[str, tuple[str, str, str]] = {}
        document_hashes: list[str] = []
        for record_id in ids:
            device_id, separator, captured_text = record_id.rpartition(":")
            if not separator or not device_id:
                _fail(f"invalid SOH history record ID: {record_id!r}")
            if not captured_text.isdigit():
                _fail(f"invalid SOH captured_ms identity: {record_id!r}")
            captured_ms = int(captured_text)
            document = self._publisher.read_soh_history_record(device_id, record_id)
            if (
                document.get("id") != record_id
                or document.get("device_id") != device_id
                or document.get("captured_ms") != captured_ms
            ):
                _fail(f"SOH Cosmos identity mismatch: {record_id}")
            etag = str(document.get("_etag") or "")
            if not etag:
                _fail(f"SOH Cosmos record has no ETag: {record_id}")
            digest = _document_digest(document)
            snapshots[record_id] = (device_id, etag, digest)
            document_hashes.append(f"{record_id}\0{digest}")
        aggregate = hashlib.sha256("\n".join(document_hashes).encode()).hexdigest()
        return ids, snapshots, aggregate

    @staticmethod
    def _partition_for_interval(
        interval: AudioInterval,
        hour_docs: Mapping[tuple[str, str], Mapping[str, Any]],
        ranges: Mapping[tuple[str, str], tuple[int, int]],
    ) -> tuple[str, str]:
        if interval.captured_ms is None:
            _fail(f"decoded interval has no capture time: {interval.event_id}")
        candidates = [
            identity
            for identity in hour_docs
            if identity[0] == interval.device_id
            and ranges[identity][0] <= interval.captured_ms < ranges[identity][1]
        ]
        if len(candidates) != 1:
            _fail(
                "decoded interval does not map to exactly one ledger partition: "
                f"{interval.device_id}/{interval.captured_ms} -> {candidates}"
            )
        return candidates[0]

    def _load_hour(
        self,
        *,
        origin: str,
        hour_doc: Mapping[str, Any],
        previous: _HourSeed | None,
    ) -> _ArchiveView:
        device_id = str(hour_doc.get("device_id") or "")
        hour_key = str(hour_doc.get("hour_key") or "")
        expected_manifest_path = self._publisher.manifest_path_for_identity(
            origin=origin,
            device_id=device_id,
            hour_key=hour_key,
        )
        if hour_doc.get("manifest_path") != expected_manifest_path:
            _fail(f"ledger manifest identity is invalid: {device_id}/{hour_key}")
        current = self._publisher.read_current_hour(
            origin=origin,
            device_id=device_id,
            hour_key=hour_key,
        )
        if current is None:
            _fail(f"current canonical hour is missing: {device_id}/{hour_key}")
        flac, manifest = current
        if not isinstance(flac, bytes) or not isinstance(manifest, dict):
            _fail(f"current canonical pair is malformed: {device_id}/{hour_key}")
        seed, segments, pcm = self._validate_current_pair(
            origin=origin,
            device_id=device_id,
            hour_key=hour_key,
            manifest_path=expected_manifest_path,
            catalog_id_path=str(hour_doc.get("catalog_id_path") or ""),
            flac=flac,
            manifest=manifest,
        )
        if previous is not None and seed != previous:
            _fail(f"current canonical hour changed during verification: {device_id}/{hour_key}")
        return _ArchiveView(seed=seed, pcm=pcm, segments=segments)

    def _validate_current_pair(
        self,
        *,
        origin: str,
        device_id: str,
        hour_key: str,
        manifest_path: str,
        catalog_id_path: str,
        flac: bytes,
        manifest: dict,
    ) -> tuple[_HourSeed, tuple[_ManifestSegment, ...], np.ndarray]:
        if (
            manifest.get("device_id") != device_id
            or manifest.get("origin") != origin
            or manifest.get("hour") != hour_key
        ):
            _fail(f"current manifest identity mismatch: {device_id}/{hour_key}")
        commit = manifest.get("_archive_commit")
        if (
            not isinstance(commit, Mapping)
            or commit.get("schema_version") != 2
            or set(commit) != {
                "schema_version",
                "transaction_id",
                "audio_blob",
                "audio_sha256",
            }
        ):
            _fail(f"current manifest is not a schema-v2 commit: {device_id}/{hour_key}")
        transaction_id = _required_sha256(
            commit.get("transaction_id"), "manifest transaction_id"
        )
        audio_sha256 = _required_sha256(
            commit.get("audio_sha256"), "manifest audio_sha256"
        )
        audio_blob = str(commit.get("audio_blob") or "")
        if not catalog_id_path or "/" not in catalog_id_path:
            _fail(f"ledger catalog identity is invalid: {device_id}/{hour_key}")
        _container, stable_audio_path = catalog_id_path.split("/", 1)
        if not stable_audio_path.endswith(".flac"):
            _fail(f"ledger catalog identity is invalid: {device_id}/{hour_key}")
        expected_audio_blob = (
            f"{stable_audio_path[:-5]}.revisions/{audio_sha256}.flac"
        )
        if (
            not audio_blob
            or audio_blob.startswith("/")
            or ".." in audio_blob.split("/")
            or audio_blob != expected_audio_blob
        ):
            _fail(f"manifest audio blob is not content-addressed: {device_id}/{hour_key}")
        if hashlib.sha256(flac).hexdigest() != audio_sha256:
            _fail(f"current FLAC hash mismatch: {device_id}/{hour_key}")
        clean_manifest = dict(manifest)
        clean_manifest.pop("_archive_commit", None)
        expected_transaction = hashlib.sha256(
            audio_sha256.encode()
            + b"\0"
            + json.dumps(
                clean_manifest,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if transaction_id != expected_transaction:
            _fail(f"current manifest transaction mismatch: {device_id}/{hour_key}")

        sample_rate = _required_int(
            manifest.get("sample_rate"), "manifest sample_rate", minimum=1
        )
        pcm = self._decode_flac(flac, sample_rate, f"{device_id}/{hour_key}")
        raw_bursts = manifest.get("bursts")
        if not isinstance(raw_bursts, list) or not raw_bursts:
            _fail(f"current manifest has no bursts: {device_id}/{hour_key}")
        if _required_int(
            manifest.get("burst_count"), "manifest burst_count", minimum=1
        ) != len(raw_bursts):
            _fail(f"current manifest burst count mismatch: {device_id}/{hour_key}")
        segments: list[_ManifestSegment] = []
        offset = 0
        for index, raw in enumerate(raw_bursts):
            if not isinstance(raw, Mapping):
                _fail(f"manifest burst {index} is not an object: {device_id}/{hour_key}")
            captured_ms = _required_int(
                raw.get("captured_ms"), f"manifest burst {index} captured_ms"
            )
            samples = _required_int(
                raw.get("samples"), f"manifest burst {index} samples", minimum=1
            )
            if offset + samples > len(pcm):
                _fail(f"manifest is longer than current FLAC: {device_id}/{hour_key}")
            segments.append(_ManifestSegment(captured_ms, samples, offset))
            offset += samples
        if offset != len(pcm):
            _fail(f"manifest sample total does not match current FLAC: {device_id}/{hour_key}")
        if _required_int(manifest.get("total_samples"), "manifest total_samples") != offset:
            _fail(f"manifest total_samples is invalid: {device_id}/{hour_key}")
        if _required_int(manifest.get("hourly_flac_bytes"), "manifest FLAC bytes") != len(flac):
            _fail(f"manifest FLAC byte count is invalid: {device_id}/{hour_key}")
        captured_values = [segment.captured_ms for segment in segments]
        if (
            manifest.get("first_captured_ms") != min(captured_values)
            or manifest.get("last_captured_ms") != max(captured_values)
        ):
            _fail(f"manifest capture bounds are invalid: {device_id}/{hour_key}")
        ordered_ranges = [segment.time_range(sample_rate) for segment in segments]
        for left, right in zip(ordered_ranges, ordered_ranges[1:]):
            if left[0] > right[0] or left[1] > right[0]:
                _fail(f"manifest burst ranges overlap or regress: {device_id}/{hour_key}")

        soh_records = manifest.get("soh_records")
        sensor_info = manifest.get("sensor_info")
        if not isinstance(soh_records, list) or not soh_records:
            _fail(f"current manifest has no embedded SOH: {device_id}/{hour_key}")
        if not isinstance(sensor_info, Mapping):
            _fail(f"current manifest has no sensor_info: {device_id}/{hour_key}")
        if (
            _required_int(sensor_info.get("soh_record_count"), "SOH record count", minimum=1)
            != len(soh_records)
        ):
            _fail(f"manifest SOH count mismatch: {device_id}/{hour_key}")
        embedded_ids: set[str] = set()
        embedded_documents: dict[str, str] = {}
        previous_soh_ms: int | None = None
        for record in soh_records:
            if not isinstance(record, Mapping):
                _fail(f"manifest SOH record is malformed: {device_id}/{hour_key}")
            if record.get("device_id") != device_id:
                _fail(f"manifest SOH device mismatch: {device_id}/{hour_key}")
            record_id = str(record.get("id") or "")
            captured_ms = _required_int(record.get("captured_ms"), "embedded SOH captured_ms")
            if record_id != f"{device_id}:{captured_ms}" or record_id in embedded_ids:
                _fail(f"manifest SOH identity is invalid: {device_id}/{hour_key}")
            if previous_soh_ms is not None and captured_ms < previous_soh_ms:
                _fail(f"manifest SOH records are not chronological: {device_id}/{hour_key}")
            previous_soh_ms = captured_ms
            embedded_ids.add(record_id)
            embedded_documents[record_id] = _document_digest(record)
        if (
            sensor_info.get("device_id") != device_id
            or sensor_info.get("soh_record_count") != len(soh_records)
            or sensor_info.get("first_soh_ms") != soh_records[0].get("captured_ms")
            or sensor_info.get("last_soh_ms") != soh_records[-1].get("captured_ms")
            or sensor_info.get("latest") != soh_records[-1]
        ):
            _fail(f"manifest sensor_info is inconsistent: {device_id}/{hour_key}")

        catalog = self._publisher.read_catalog_entry(device_id, catalog_id_path)
        catalog_snapshot = self._catalog_snapshot(
            catalog,
            origin=origin,
            device_id=device_id,
            hour_key=hour_key,
            catalog_id_path=catalog_id_path,
            transaction_id=transaction_id,
            audio_blob=audio_blob,
            flac_bytes=len(flac),
            sample_rate=sample_rate,
            burst_count=len(segments),
            first_captured_ms=min(captured_values),
            last_captured_ms=max(captured_values),
        )
        canonical_pcm = np.ascontiguousarray(pcm, dtype="<i2")
        canonical_pcm.setflags(write=False)
        seed = _HourSeed(
            device_id=device_id,
            origin=origin,
            hour_key=hour_key,
            transaction_id=transaction_id,
            audio_sha256=audio_sha256,
            manifest_sha256=hashlib.sha256(_canonical_json(manifest)).hexdigest(),
            archive_pcm_sha256=hashlib.sha256(canonical_pcm.tobytes()).hexdigest(),
            sample_rate=sample_rate,
            manifest_path=manifest_path,
            catalog_id_path=catalog_id_path,
            catalog=catalog_snapshot,
            soh_record_count=len(soh_records),
            embedded_soh_ids=frozenset(embedded_ids),
            embedded_soh_documents=tuple(sorted(embedded_documents.items())),
        )
        return seed, tuple(segments), canonical_pcm

    def _decode_flac(self, flac: bytes, sample_rate: int, identity: str) -> np.ndarray:
        try:
            with sf.SoundFile(io.BytesIO(flac)) as audio:
                if audio.format != "FLAC" or audio.channels != 1:
                    _fail(f"current archive is not mono FLAC: {identity}")
                if int(audio.samplerate) != sample_rate:
                    _fail(f"current FLAC sample rate mismatch: {identity}")
                decoded_bytes = int(audio.frames) * np.dtype(np.int16).itemsize
                if decoded_bytes > self._source_config.max_archive_pcm_bytes:
                    _fail(f"current FLAC exceeds decoded PCM limit: {identity}")
                pcm = audio.read(dtype="int16", always_2d=True)
        except CanonicalCleanupVerificationError:
            raise
        except Exception as exc:  # noqa: BLE001 -- libsndfile boundary
            raise CanonicalCleanupVerificationError(
                f"current FLAC cannot be decoded: {identity}"
            ) from exc
        if pcm.ndim != 2 or pcm.shape[1] != 1:
            _fail(f"current FLAC decoded with an invalid shape: {identity}")
        return pcm[:, 0]

    @staticmethod
    def _catalog_snapshot(
        catalog: Mapping[str, Any],
        *,
        origin: str,
        device_id: str,
        hour_key: str,
        catalog_id_path: str,
        transaction_id: str,
        audio_blob: str,
        flac_bytes: int,
        sample_rate: int,
        burst_count: int,
        first_captured_ms: int,
        last_captured_ms: int,
    ) -> _CatalogSnapshot:
        expected_doc_id = catalog_id_path.translate({ord(c): "_" for c in "/\\?#"})
        container = catalog_id_path.split("/", 1)[0]
        expected_blob_path = f"{container}/{audio_blob}"
        values = {
            "id": catalog.get("id"),
            "device_id": catalog.get("device_id"),
            "origin": catalog.get("origin"),
            "hour": catalog.get("hour"),
            "blob_path": catalog.get("blob_path"),
            "catalog_id_path": catalog.get("catalog_id_path"),
            "archive_transaction_id": catalog.get("archive_transaction_id"),
            "size_bytes": catalog.get("size_bytes"),
            "sample_rate": catalog.get("sample_rate"),
            "burst_count": catalog.get("burst_count"),
            "first_captured_ms": catalog.get("first_captured_ms"),
            "last_captured_ms": catalog.get("last_captured_ms"),
        }
        expected = {
            "id": expected_doc_id,
            "device_id": device_id,
            "origin": origin,
            "hour": hour_key,
            "blob_path": expected_blob_path,
            "catalog_id_path": catalog_id_path,
            "archive_transaction_id": transaction_id,
            "size_bytes": flac_bytes,
            "sample_rate": sample_rate,
            "burst_count": burst_count,
            "first_captured_ms": first_captured_ms,
            "last_captured_ms": last_captured_ms,
        }
        for field in (
            "size_bytes",
            "sample_rate",
            "burst_count",
            "first_captured_ms",
            "last_captured_ms",
        ):
            if type(values[field]) is not int:
                _fail(
                    f"audio catalog {field} is not an integer: "
                    f"{device_id}/{hour_key}"
                )
        if values != expected:
            _fail(
                "audio catalog row does not match current canonical hour: "
                f"{device_id}/{hour_key}"
            )
        etag = str(catalog.get("_etag") or "")
        if not etag:
            _fail(f"audio catalog row has no ETag: {device_id}/{hour_key}")
        return _CatalogSnapshot(
            etag=etag,
            document_sha256=_document_digest(catalog),
            document_id=expected_doc_id,
            device_id=device_id,
            origin=origin,
            hour_key=hour_key,
            blob_path=expected_blob_path,
            catalog_id_path=catalog_id_path,
            transaction_id=transaction_id,
            size_bytes=flac_bytes,
            sample_rate=sample_rate,
            burst_count=burst_count,
            first_captured_ms=first_captured_ms,
            last_captured_ms=last_captured_ms,
        )

    @staticmethod
    def _voice_result_score(result: Any) -> float:
        value = getattr(result, "voice_score", result)
        try:
            score = float(value)
        except (TypeError, ValueError) as exc:
            raise CanonicalCleanupVerificationError(
                "voice classifier returned no numeric score"
            ) from exc
        if not math.isfinite(score) or not 0 <= score <= 1:
            raise CanonicalCleanupVerificationError(
                "voice classifier returned a score outside [0, 1]"
            )
        return score

    def _voice_score(self, interval: AudioInterval) -> float:
        return self._voice_result_score(
            self._voice.score(interval.pcm, interval.sample_rate)
        )

    @staticmethod
    def _match_interval(
        interval: AudioInterval, view: _ArchiveView
    ) -> tuple[int, int] | None:
        if interval.sample_rate != view.seed.sample_rate:
            _fail(f"source/current sample-rate mismatch: {interval.event_id}")
        source_range = _source_range(interval)
        containing: list[tuple[int, _ManifestSegment, int]] = []
        partial_overlap = False
        for index, segment in enumerate(view.segments):
            segment_range = segment.time_range(view.seed.sample_rate)
            if segment_range[0] <= source_range[0] and source_range[1] <= segment_range[1]:
                offset = (source_range[0] - segment_range[0]) * view.seed.sample_rate
                if offset.denominator != 1:
                    _fail(f"source interval is not sample-aligned: {interval.event_id}")
                containing.append((index, segment, int(offset)))
            elif max(source_range[0], segment_range[0]) < min(source_range[1], segment_range[1]):
                partial_overlap = True
        if len(containing) > 1:
            _fail(f"source interval has ambiguous canonical coverage: {interval.event_id}")
        if not containing:
            if partial_overlap:
                _fail(f"source interval partially overlaps canonical PCM: {interval.event_id}")
            return None
        index, segment, within_segment = containing[0]
        start = segment.pcm_offset + within_segment
        end = start + interval.sample_count
        actual = view.pcm[start:end]
        expected = np.asarray(interval.pcm, dtype="<i2").reshape(-1)
        if len(actual) != interval.sample_count or not np.array_equal(actual, expected):
            _fail(f"source interval PCM differs from current canonical audio: {interval.event_id}")
        return index, within_segment

    @staticmethod
    def _validate_coverage(
        hour_docs: Mapping[tuple[str, str], Mapping[str, Any]],
        observed_identities: Mapping[tuple[str, str], list[str]],
        coverage: Mapping[tuple[str, str], _Coverage],
    ) -> None:
        for identity, hour_doc in hour_docs.items():
            label = f"{identity[0]}/{identity[1]}"
            value = coverage[identity]
            expected_intervals = _required_int(
                hour_doc.get("expected_intervals"), f"{label} expected intervals"
            )
            expected_samples = _required_int(
                hour_doc.get("expected_samples"), f"{label} expected samples"
            )
            retained_intervals = _required_int(
                hour_doc.get("retained_intervals"), f"{label} retained intervals"
            )
            retained_samples = _required_int(
                hour_doc.get("retained_samples"), f"{label} retained samples"
            )
            omitted_intervals = _required_int(
                hour_doc.get("voice_omitted_intervals"), f"{label} omitted intervals"
            )
            if (
                value.observed_intervals != expected_intervals
                or value.observed_samples != expected_samples
                or value.retained_intervals != retained_intervals
                or value.retained_samples != retained_samples
                or value.omitted_intervals != omitted_intervals
                or value.omitted_samples != expected_samples - retained_samples
            ):
                _fail(f"source PCM coverage does not match ledger reconciliation: {label}")
            if _identity_digest(observed_identities[identity]) != hour_doc.get(
                "interval_identities_sha256"
            ):
                _fail(f"source interval identity digest changed: {label}")

    def _end_fence(
        self,
        seeds: Mapping[tuple[str, str], _HourSeed],
        soh_snapshots: Mapping[str, tuple[str, str, str]],
    ) -> None:
        for identity, seed in sorted(seeds.items()):
            if not self._publisher.is_current_commit(
                origin=seed.catalog.origin,
                device_id=identity[0],
                hour_key=identity[1],
                transaction_id=seed.transaction_id,
            ):
                _fail(
                    "canonical manifest was superseded during verification: "
                    f"{identity[0]}/{identity[1]}"
                )
            catalog = self._publisher.read_catalog_entry(
                identity[0], seed.catalog_id_path
            )
            repeated = self._catalog_snapshot(
                catalog,
                origin=seed.catalog.origin,
                device_id=identity[0],
                hour_key=identity[1],
                catalog_id_path=seed.catalog_id_path,
                transaction_id=seed.transaction_id,
                audio_blob=seed.catalog.blob_path.split("/", 1)[1],
                flac_bytes=seed.catalog.size_bytes,
                sample_rate=seed.sample_rate,
                burst_count=seed.catalog.burst_count,
                first_captured_ms=seed.catalog.first_captured_ms,
                last_captured_ms=seed.catalog.last_captured_ms,
            )
            if repeated != seed.catalog:
                _fail(f"audio catalog row changed during verification: {identity[0]}/{identity[1]}")
        for record_id, (device_id, etag, digest) in sorted(soh_snapshots.items()):
            current = self._publisher.read_soh_history_record(device_id, record_id)
            if (
                str(current.get("_etag") or "") != etag
                or _document_digest(current) != digest
            ):
                _fail(f"SOH history record changed during verification: {record_id}")
