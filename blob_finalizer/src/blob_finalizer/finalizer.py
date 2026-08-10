"""Durable Blob-source archival state machine.

This adapter owns source/queue safety and live admission.  It deliberately does
not own the reader-facing archive contract: every retained device-hour is handed
to ``archiver.ArchivePublisher`` as the same ``HourBucket`` used by the Redis
stream adapter.
"""

from __future__ import annotations

import hashlib
import io
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Protocol

import numpy as np
import soundfile as sf

from archiver.packager import Burst, HourBucket

from .admission import (
    AdmissionResult,
    Disposition,
    LiveAdmissionController,
    LiveEvent,
)
from .config import SourceConfig
from .ledger import (
    HourDisposition,
    HourExpectation,
    IncompleteSource,
    Lease,
    SourceLedger,
    canonical_source_key,
)
from .models import AudioInterval, DownloadedSource, PacketDescriptor, TimestampStatus
from .partition import ArchivePartitionResolver, SourcePartitionPlan
from .runtime import FinalizerConfig, FinalizerMode
from .source import (
    GovMetadataResolver,
    InvalidAudioError,
    deterministic_event_id,
    open_packet,
)


class FinalizationError(RuntimeError):
    pass


class FinalizerDisabled(FinalizationError):
    pass


class SourceNotAllowed(FinalizationError):
    pass


class SourceClockInvalid(FinalizationError):
    """The source is retained/quarantined because archive time is unsafe."""


class VoiceClassifier(Protocol):
    def score(self, pcm16: np.ndarray, sample_rate: int) -> Any: ...


class Publisher(Protocol):
    def publish_hour(self, bucket: HourBucket) -> Any: ...

    def manifest_path_for(self, bucket: HourBucket) -> str: ...

    def partition_keys_for_hour(
        self, device_id: str, clock_hour_key: str, *, origin: str
    ) -> tuple[str, ...]: ...

    def resolve_partition_window(
        self,
        *,
        origin: str,
        device_id: str,
        clock_hour_key: str,
        proposed_window: int,
    ) -> int: ...


class SohStore(Protocol):
    def write_soh_history(
        self, device_id: str, soh: dict, *, strict: bool = False
    ) -> str | None: ...


class RecoveryManager(Protocol):
    def preserve(self, source: DownloadedSource) -> Any: ...

    def tier_archive(
        self, proof: Any, *, completion_allowed: Callable[[], bool]
    ) -> None: ...


class LatestState(Protocol):
    def update_soh(self, device_id: str, record: Mapping[str, Any]) -> bool: ...

    def update_audio(
        self, device_id: str, *, captured_ms: int, received_ms: int,
        site: str, origin: str, sample_rate: int, ring: str,
        latitude: Any, longitude: Any, altitude: Any,
    ) -> bool: ...

    def update_metadata(
        self, device_id: str, *, captured_ms: int, metadata: Mapping[str, Any]
    ) -> bool: ...


def _identity_digest(identities) -> str:
    """Stable set proof; event identities are fixed-width lowercase SHA-256."""

    return hashlib.sha256("\n".join(sorted(identities)).encode()).hexdigest()


@dataclass(frozen=True)
class SourcePlan:
    expected_hours: frozenset[tuple[str, str]]
    hour_expectations: tuple[HourExpectation, ...]
    expected_recent_events: int
    interval_count: int


@dataclass
class _HourWork:
    bucket: HourBucket
    expectation: HourExpectation
    expected_intervals: int = 0
    retained_intervals: int = 0
    voice_omitted_intervals: int = 0
    expected_samples: int = 0
    retained_samples: int = 0
    interval_identities: list[str] = field(default_factory=list)

    def observe(self, interval: AudioInterval) -> None:
        assert interval.captured_ms is not None
        self.expected_intervals += 1
        self.expected_samples += interval.sample_count
        self.interval_identities.append(interval.event_id)
        captured_ms = int(interval.captured_ms)
        first = self.bucket.soh_window_first_captured_ms
        last = self.bucket.soh_window_last_captured_ms
        self.bucket.soh_window_first_captured_ms = (
            captured_ms if first is None else min(first, captured_ms)
        )
        self.bucket.soh_window_last_captured_ms = (
            captured_ms if last is None else max(last, captured_ms)
        )

    def proof(self) -> HourExpectation:
        return HourExpectation(
            device_id=self.bucket.device_id,
            hour_key=self.bucket.hour_key,
            expected_intervals=self.expected_intervals,
            expected_samples=self.expected_samples,
            interval_identities_sha256=_identity_digest(self.interval_identities),
        )


@dataclass
class _ObservedHour:
    device_id: str
    hour_key: str
    intervals: int = 0
    samples: int = 0
    identities: list[str] = field(default_factory=list)

    def observe(self, interval: AudioInterval) -> None:
        self.intervals += 1
        self.samples += interval.sample_count
        self.identities.append(interval.event_id)

    def proof(self) -> HourExpectation:
        return HourExpectation(
            device_id=self.device_id,
            hour_key=self.hour_key,
            expected_intervals=self.intervals,
            expected_samples=self.samples,
            interval_identities_sha256=_identity_digest(self.identities),
        )


@dataclass(frozen=True)
class FinalizationResult:
    source_key: str
    state: str
    hours_reconciled: int
    recent_events_settled: int
    redis_counts: Mapping[str, int]
    recovery_proof: Any = None
    authoritative: bool = True
    queue_ack_allowed: bool = False


def _interval_offsets(descriptor: PacketDescriptor):
    offset = 0
    while offset < descriptor.frames:
        sample_count = min(descriptor.interval_frames, descriptor.frames - offset)
        if sample_count < descriptor.interval_frames // 2:
            break
        yield offset, sample_count
        offset += sample_count


def plan_source(
    descriptor: PacketDescriptor,
    *,
    accepted_ms: int,
    live_window_ms: int,
    max_future_skew_ms: int,
    include_live: bool,
    archive_partitions: SourcePartitionPlan | None = None,
) -> SourcePlan:
    """Build a deterministic, PCM-free reconciliation plan.

    ``accepted_ms`` is the ledger's first-receipt time and never changes across
    retry.  An interval that was live-eligible then remains an expected event;
    if it ages out during work, admission records ``expired`` rather than making
    the expected count shrink on restart.
    """
    metadata = descriptor.metadata
    if metadata.timestamp_status is not TimestampStatus.VALID:
        raise SourceClockInvalid(
            f"source capture time is {metadata.timestamp_status.value}"
        )
    assert metadata.captured_ms is not None
    planned_hours: dict[tuple[str, str], dict[str, Any]] = {}
    recent = 0
    interval_count = 0
    from datetime import datetime, timezone

    for offset, _sample_count in _interval_offsets(descriptor):
        captured_ms = metadata.captured_ms + int(
            offset / descriptor.sample_rate * 1000
        )
        if captured_ms > accepted_ms + max_future_skew_ms:
            raise SourceClockInvalid("source extends beyond the future-skew policy")
        try:
            clock_hour_key = datetime.fromtimestamp(
                captured_ms / 1000, tz=timezone.utc
            ).strftime("%Y/%m/%d/%H")
        except (OverflowError, OSError, ValueError) as exc:
            raise SourceClockInvalid("source capture time cannot be partitioned") from exc
        for channel in range(descriptor.channels):
            device_id = metadata.channel_device_id(channel, descriptor.channels)
            hour_key = (
                archive_partitions.archive_key(device_id, captured_ms)
                if archive_partitions is not None
                else clock_hour_key
            )
            key = (device_id, hour_key)
            hour = planned_hours.setdefault(key, {
                "intervals": 0,
                "samples": 0,
                "identities": [],
            })
            hour["intervals"] += 1
            hour["samples"] += _sample_count
            hour["identities"].append(deterministic_event_id(
                descriptor.source.source_id, channel, offset
            ))
            interval_count += 1
            if include_live and accepted_ms <= captured_ms + live_window_ms:
                recent += 1
    if interval_count != descriptor.expected_intervals:
        raise IncompleteSource(
            "packet descriptor interval count disagrees with its frame plan"
        )
    expectations = tuple(
        HourExpectation(
            device_id=device_id,
            hour_key=hour_key,
            expected_intervals=int(proof["intervals"]),
            expected_samples=int(proof["samples"]),
            interval_identities_sha256=_identity_digest(proof["identities"]),
        )
        for (device_id, hour_key), proof in sorted(planned_hours.items())
    )
    return SourcePlan(
        expected_hours=frozenset(planned_hours),
        hour_expectations=expectations,
        expected_recent_events=recent,
        interval_count=interval_count,
    )


def _flac(pcm: np.ndarray, sample_rate: int) -> bytes:
    buffer = io.BytesIO()
    sf.write(buffer, pcm, sample_rate, format="FLAC", subtype="PCM_16")
    return buffer.getvalue()


class BlobFinalizer:
    def __init__(
        self,
        config: FinalizerConfig,
        source_config: SourceConfig,
        *,
        ledger: SourceLedger,
        publisher: Publisher,
        soh_store: SohStore,
        voice: VoiceClassifier,
        admission: LiveAdmissionController | None,
        recovery: RecoveryManager | None,
        resolver: GovMetadataResolver,
        latest_state: LatestState | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self.config = config
        self.source_config = source_config
        self.ledger = ledger
        self.publisher = publisher
        self.soh_store = soh_store
        self.voice = voice
        self.admission = admission
        self.recovery = recovery
        self.resolver = resolver
        self.latest_state = latest_state
        self.partitions = ArchivePartitionResolver(publisher, config)
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        if config.mode is FinalizerMode.ACTIVE and (admission is None or recovery is None):
            raise ValueError("active finalizer requires live admission and recovery storage")
        if source_config.live_window_ms != config.live_window_ms:
            raise ValueError("source and admission live windows must match")
        if source_config.max_future_skew_ms != config.max_future_skew_ms:
            raise ValueError("source and runtime future-skew policies must match")

    def _maybe_renew(self, lease: Lease, *, force: bool = False) -> Lease:
        now = self.clock_ms()
        remaining = lease.expires_ms - now
        if force or remaining <= self.config.worker_lease_ms // 3:
            return self.ledger.renew(lease, self.config.worker_lease_ms)
        return lease

    def _write_soh(self, lease: Lease, descriptor: PacketDescriptor) -> None:
        record = descriptor.metadata.normalized_soh
        if record is None:
            self.ledger.record_soh_absent(lease)
            return
        ids: list[str] = []
        for channel in range(descriptor.channels):
            device_id = descriptor.metadata.channel_device_id(
                channel, descriptor.channels
            )
            record_id = self.soh_store.write_soh_history(
                device_id, dict(record), strict=self.config.soh_required
            )
            if self.config.soh_required and not record_id:
                raise FinalizationError(f"SOH history did not commit for {device_id}")
            if record_id:
                ids.append(record_id)
        if ids:
            self.ledger.record_soh_history_many(lease, record_ids=ids)
        else:
            self.ledger.record_soh_absent(lease)

    def _new_work(
        self, interval: AudioInterval, expectation: HourExpectation
    ) -> _HourWork:
        assert interval.hour_key is not None
        return _HourWork(
            bucket=HourBucket(
                device_id=interval.device_id,
                origin=interval.origin,
                hour_key=interval.hour_key,
                opened_monotonic=time.monotonic(),
                sample_rate=interval.sample_rate,
                site=interval.site,
                bypass_voice=True,
                src_stream="blob-finalizer",
            ),
            expectation=expectation,
        )

    @staticmethod
    def _voice_score(result: Any) -> float:
        value = getattr(result, "voice_score", result)
        try:
            return float(value)
        except (TypeError, ValueError) as exc:
            raise FinalizationError("voice classifier returned no numeric score") from exc

    def _record_event(
        self, lease: Lease, interval: AudioInterval, result: AdmissionResult
    ) -> None:
        mapping = {
            Disposition.PUBLISHED: "delivered",
            Disposition.DUPLICATE: "duplicate",
            Disposition.ARCHIVE_ONLY_AGE: "expired",
            Disposition.EXPIRED_WHILE_WAITING: "expired",
            Disposition.ARCHIVE_ONLY_INVALID_TIME: "invalid_time",
            Disposition.ARCHIVE_ONLY_FUTURE_TIME: "invalid_time",
        }
        if not result.settled:
            raise FinalizationError(
                f"live event {interval.event_id} deferred: {result.reason}"
            )
        disposition = mapping.get(result.disposition)
        if disposition is None:
            raise FinalizationError(
                f"unsupported live disposition {result.disposition.value}"
            )
        self.ledger.record_event(
            lease,
            event_id=interval.event_id,
            disposition=disposition,
            stream=interval.stream,
            redis_id=result.redis_id,
        )

    def _verify_work(self, work: _HourWork) -> HourExpectation:
        """Prove the decode matches the descriptor before anything is published.

        Split out of _publish_work so a batched publish can verify EVERY source
        individually and still commit their bursts as one archive object: the
        proof is per source, the commit is shared.
        """
        proof = work.proof()
        if proof != work.expectation:
            raise IncompleteSource(
                "decoded hour does not match descriptor before publication: "
                f"{proof.identity}"
            )
        return proof

    def _hour_disposition(
        self, work: _HourWork, proof: HourExpectation, commit: Any | None
    ) -> HourDisposition:
        """Per-source ledger disposition for one archive hour.

        ``commit`` is None when nothing was retained (policy omission). When a
        batch shares one publish, every contributing source records its own
        counts against that same commit -- which is accurate, since they really
        did land in one archive object.
        """
        if commit is None:
            return HourDisposition(
                device_id=work.bucket.device_id,
                hour_key=work.bucket.hour_key,
                expected_intervals=work.expected_intervals,
                retained_intervals=0,
                voice_omitted_intervals=work.voice_omitted_intervals,
                expected_samples=work.expected_samples,
                retained_samples=0,
                disposition="policy_omitted",
                interval_identities_sha256=proof.interval_identities_sha256,
            )
        archive_commit = commit.manifest.get("_archive_commit") or {}
        return HourDisposition(
            device_id=work.bucket.device_id,
            hour_key=work.bucket.hour_key,
            expected_intervals=work.expected_intervals,
            retained_intervals=work.retained_intervals,
            voice_omitted_intervals=work.voice_omitted_intervals,
            expected_samples=work.expected_samples,
            retained_samples=work.retained_samples,
            disposition="committed",
            interval_identities_sha256=proof.interval_identities_sha256,
            transaction_id=str(archive_commit.get("transaction_id") or ""),
            audio_sha256=str(archive_commit.get("audio_sha256") or ""),
            manifest_path=self.publisher.manifest_path_for(work.bucket),
            catalog_id_path=commit.catalog_id_path,
        )

    def _publish_work(self, lease: Lease, work: _HourWork) -> Lease:
        lease = self._maybe_renew(lease, force=True)
        proof = self._verify_work(work)
        if work.retained_intervals == 0:
            disposition = self._hour_disposition(work, proof, None)
        else:
            commit = self.publisher.publish_hour(work.bucket)
            disposition = self._hour_disposition(work, proof, commit)
        self.ledger.record_hour(lease, disposition)
        return self._maybe_renew(lease)

    def _repair_legacy_dispositions(
        self, lease: Lease, source_key: str
    ) -> tuple[Lease, dict]:
        """Converge children written before atomic summary transactions.

        A pre-transactional worker could crash after creating an hour/event
        child but before incrementing the source summary.  Those children lack
        ``summary_counted``.  Repair them before building the completed sets;
        otherwise normal resume logic would skip the already-present child and
        leave the completion counter permanently short.
        """
        reconciliation = self.ledger.reconciliation(source_key)
        for doc in reconciliation["hours"]:
            if doc.get("summary_counted") is True:
                continue
            lease = self._maybe_renew(lease)
            self.ledger.record_hour(
                lease,
                HourDisposition(**{
                    field: doc[field]
                    for field in HourDisposition.__dataclass_fields__
                }),
            )
        for doc in reconciliation["events"]:
            if doc.get("summary_counted") is True:
                continue
            lease = self._maybe_renew(lease)
            self.ledger.record_event(
                lease,
                event_id=doc["event_id"],
                disposition=doc["disposition"],
                stream=doc["stream"],
                redis_id=doc.get("redis_id", ""),
            )
        return lease, self.ledger.reconciliation(source_key)

    def _live_event(
        self, interval: AudioInterval, flac: bytes, resolved: Any,
        source_alias: str,
    ) -> LiveEvent:
        location = resolved.location
        return LiveEvent(
            stream=interval.stream,
            maxlen=20_000 if interval.ring == "owa" else 10_000,
            device_id=interval.device_id,
            captured_ms=interval.captured_ms,
            sample_rate=interval.sample_rate,
            duration_ms=interval.duration_ms,
            audio=flac,
            event_id=interval.event_id,
            source_id=interval.source_id,
            source_sha256=interval.source_sha256,
            source_channel=interval.source_channel,
            source_offset_samples=interval.source_offset_samples,
            site=interval.site,
            origin=interval.origin,
            seq=interval.seq,
            lat="" if location.latitude is None else str(location.latitude),
            lon="" if location.longitude is None else str(location.longitude),
            alt="" if location.altitude is None else str(location.altitude),
            extra_fields={"ring": interval.ring, "source_alias": source_alias},
        )

    def _result(
        self,
        source_key: str,
        *,
        state: str,
        authoritative: bool,
        recovery_proof: Any = None,
        queue_ack_allowed: bool,
    ) -> FinalizationResult:
        reconciliation = self.ledger.reconciliation(source_key)
        return FinalizationResult(
            source_key=source_key,
            state=state,
            hours_reconciled=reconciliation["hour_documents"],
            recent_events_settled=reconciliation["event_documents"],
            redis_counts=dict(self.admission.counters) if self.admission else {},
            recovery_proof=recovery_proof,
            authoritative=authoritative,
            queue_ack_allowed=queue_ack_allowed,
        )

    def _finish_recovery(
        self, source: DownloadedSource, source_key: str, lease: Lease
    ) -> FinalizationResult:
        assert self.recovery is not None
        lease = self._maybe_renew(lease, force=True)
        proof = self.recovery.preserve(source)
        self.ledger.record_recovery(
            lease,
            recovery_container=proof.container,
            recovery_blob=proof.blob,
            recovery_etag=proof.etag,
            recovery_sha256=proof.sha256,
            bytes_verified=proof.bytes_verified,
        )
        # ``raw_archived`` means the online recovery bytes were fully re-read,
        # checksum/length verified, and recorded durably. Commit that proof
        # before optional tiering: a crash after Archive transition must resume
        # from the ledger rather than trying to download an offline object.
        self.ledger.transition(lease, "raw_archived")
        if self.config.tier_recovery_enabled:
            self.recovery.tier_archive(
                proof,
                completion_allowed=lambda: (
                    self.ledger.require(source_key).get("state")
                    in {"raw_archived", "raw_deleted"}
                    and self.ledger.require(source_key).get("recovery_verified") is True
                ),
            )
        return self._result(
            source_key,
            state="raw_archived",
            authoritative=True,
            recovery_proof=proof,
            queue_ack_allowed=self.ledger.ack_allowed(source_key),
        )

    def process(
        self,
        source: DownloadedSource,
        *,
        owner: str,
        source_alias: str = "",
        allow_live: bool = True,
    ) -> FinalizationResult:
        if self.config.mode is FinalizerMode.DISABLED:
            raise FinalizerDisabled("Blob Finalizer is disabled")
        if not isinstance(allow_live, bool):
            raise ValueError("allow_live must be a boolean")
        authoritative = self.config.mode is FinalizerMode.ACTIVE
        live_delivery = authoritative and allow_live
        if authoritative and not self.config.source_allowed(
            source.source_id, source.ref.name, source_alias
        ):
            raise SourceNotAllowed(f"source is outside the active allowlist: {source_alias}")

        key_generation = source.ref.generation + (
            "|shadow" if not authoritative else ""
        )
        source_key = canonical_source_key(
            source.ref.account,
            source.ref.container,
            source.ref.name,
            key_generation,
        )
        summary = self.ledger.receive(
            source_key=source_key,
            account=source.ref.account,
            container=source.ref.container,
            blob_name=source.ref.name,
            immutable_version=source.ref.generation,
            source_sha256=source.sha256,
            source_size_bytes=source.size_bytes,
        )
        lease = self.ledger.acquire(source_key, owner, self.config.worker_lease_ms)
        accepted_ms = int(summary["created_ms"])
        resumed_state = self.ledger.require(source_key).get("state")
        if resumed_state in {"raw_archived", "raw_deleted"}:
            return self._result(
                source_key,
                state=resumed_state,
                authoritative=authoritative,
                queue_ack_allowed=True,
            )
        if resumed_state == "complete":
            if authoritative:
                return self._finish_recovery(source, source_key, lease)
            return self._result(
                source_key,
                state="complete",
                authoritative=False,
                queue_ack_allowed=True,
            )

        with open_packet(
            source,
            self.resolver,
            self.source_config,
            now_ms=accepted_ms,
        ) as packet:
            descriptor = packet.descriptor
            validated_plan = plan_source(
                descriptor,
                accepted_ms=accepted_ms,
                live_window_ms=self.config.live_window_ms,
                max_future_skew_ms=self.config.max_future_skew_ms,
                include_live=live_delivery,
            )
            partition_plan = self.partitions.plan(descriptor)
            plan = plan_source(
                descriptor,
                accepted_ms=accepted_ms,
                live_window_ms=self.config.live_window_ms,
                max_future_skew_ms=self.config.max_future_skew_ms,
                include_live=live_delivery,
                archive_partitions=partition_plan,
            )
            if (
                plan.interval_count != validated_plan.interval_count
                or plan.expected_recent_events
                != validated_plan.expected_recent_events
                or plan.expected_hours != partition_plan.expected_hours
            ):
                raise IncompleteSource(
                    "archive partition plan disagrees with the packet descriptor"
                )
            self.ledger.initialize_work(
                lease,
                hour_expectations=plan.hour_expectations,
                expected_recent_events=plan.expected_recent_events,
            )
            self.ledger.record_source_metadata(
                lease, dict(descriptor.metadata.raw_metadata)
            )
            self._write_soh(lease, descriptor)

            lease, reconciliation = self._repair_legacy_dispositions(
                lease, source_key
            )
            completed_hours = {
                doc.get("identity") for doc in reconciliation["hours"]
            }
            completed_events = {
                doc.get("event_id") for doc in reconciliation["events"]
            }
            expectations = {
                expectation.identity: expectation
                for expectation in plan.hour_expectations
            }
            decoded: dict[str, _ObservedHour] = {}
            current: dict[str, _HourWork] = {}
            working_set_bytes = 0
            latest_intervals: dict[str, AudioInterval] = {}

            for interval in packet.iter_intervals():
                lease = self._maybe_renew(lease)
                if interval.hour_key is None or interval.captured_ms is None:
                    raise SourceClockInvalid("decoded interval has no UTC hour")
                interval = replace(
                    interval,
                    hour_key=partition_plan.archive_key(
                        interval.device_id, interval.captured_ms
                    ),
                )
                identity = f"{interval.device_id}/{interval.hour_key}"
                expectation = expectations.get(identity)
                if expectation is None:
                    raise IncompleteSource(
                        f"decoder produced an unplanned archive partition: {identity}"
                    )
                observed = decoded.setdefault(
                    identity,
                    _ObservedHour(interval.device_id, interval.hour_key),
                )
                observed.observe(interval)

                # Live delivery is independent of canonical voice omission.
                flac: bytes | None = None
                if live_delivery and interval.event_id not in completed_events:
                    eligible = interval.eligible_until_ms
                    if eligible is not None and accepted_ms <= eligible:
                        flac = _flac(interval.pcm, interval.sample_rate)
                        assert self.admission is not None
                        result = self.admission.admit(
                            self._live_event(
                                interval, flac, descriptor.metadata, source_alias
                            )
                        )
                        self._record_event(lease, interval, result)
                        completed_events.add(interval.event_id)
                        if result.disposition in {
                            Disposition.PUBLISHED, Disposition.DUPLICATE
                        }:
                            latest_intervals[interval.device_id] = interval

                if identity in completed_hours:
                    prior = current.get(interval.device_id)
                    if prior is not None and prior.bucket.hour_key != interval.hour_key:
                        lease = self._publish_work(lease, prior)
                        completed_hours.add(
                            f"{prior.bucket.device_id}/{prior.bucket.hour_key}"
                        )
                        working_set_bytes -= sum(
                            len(burst.flac) for burst in prior.bucket.bursts
                        )
                        del current[interval.device_id]
                    continue
                work = current.get(interval.device_id)
                if work is None or work.bucket.hour_key != interval.hour_key:
                    if work is not None:
                        lease = self._publish_work(lease, work)
                        completed_hours.add(
                            f"{work.bucket.device_id}/{work.bucket.hour_key}"
                        )
                        working_set_bytes -= sum(
                            len(burst.flac) for burst in work.bucket.bursts
                        )
                    work = self._new_work(interval, expectation)
                    current[interval.device_id] = work
                work.observe(interval)
                voice_score = self._voice_score(
                    self.voice.score(interval.pcm, interval.sample_rate)
                )
                if voice_score >= self.config.voice_threshold:
                    work.voice_omitted_intervals += 1
                    continue
                retained_pcm_bytes = (
                    work.retained_samples * np.dtype(np.int16).itemsize
                    + int(interval.pcm.nbytes)
                )
                if retained_pcm_bytes > self.source_config.max_archive_pcm_bytes:
                    raise InvalidAudioError(
                        "retained archive PCM exceeds the configured partition "
                        "limit"
                    )
                if flac is None:
                    flac = _flac(interval.pcm, interval.sample_rate)
                if working_set_bytes + len(flac) > self.source_config.max_hour_working_set_bytes:
                    raise InvalidAudioError(
                        "retained archive intervals exceed the configured "
                        "hour working-set limit"
                    )
                work.retained_intervals += 1
                work.retained_samples += interval.sample_count
                working_set_bytes += len(flac)
                work.bucket.add(Burst(
                    device_id=interval.device_id,
                    origin=interval.origin,
                    seq=interval.seq,
                    captured_ms=int(interval.captured_ms),
                    sample_rate=interval.sample_rate,
                    site=interval.site,
                    flac=flac,
                    codec="flac",
                    bypass_voice=True,
                    src_stream="blob-finalizer",
                ))

            for work in list(current.values()):
                identity = f"{work.bucket.device_id}/{work.bucket.hour_key}"
                if identity not in completed_hours:
                    lease = self._publish_work(lease, work)
                    completed_hours.add(identity)
                    working_set_bytes -= sum(
                        len(burst.flac) for burst in work.bucket.bursts
                    )

            if working_set_bytes != 0:
                raise IncompleteSource("archive working-set accounting did not converge")
            self.ledger.record_decode_complete(
                lease, (observed.proof() for observed in decoded.values())
            )

            self.ledger.transition(lease, "archive_committed")
            if plan.expected_recent_events:
                self.ledger.transition(lease, "recent_detection_pending")
            self.ledger.transition(lease, "complete")

            if live_delivery and self.latest_state is not None:
                self._update_latest(descriptor, latest_intervals)

        if not authoritative:
            return self._result(
                source_key,
                state="complete",
                authoritative=False,
                queue_ack_allowed=True,
            )
        return self._finish_recovery(source, source_key, lease)

    def _update_latest(
        self,
        descriptor: PacketDescriptor,
        latest_intervals: Mapping[str, AudioInterval],
    ) -> None:
        assert self.latest_state is not None
        metadata = descriptor.metadata
        record = metadata.normalized_soh
        received_ms = self.clock_ms()
        for device_id, interval in latest_intervals.items():
            assert interval.captured_ms is not None
            if record is not None:
                self.latest_state.update_soh(device_id, record)
            self.latest_state.update_audio(
                device_id,
                captured_ms=interval.captured_ms,
                received_ms=received_ms,
                site=metadata.site,
                origin=metadata.origin,
                sample_rate=descriptor.sample_rate,
                ring=metadata.ring,
                latitude=metadata.location.latitude,
                longitude=metadata.location.longitude,
                altitude=metadata.location.altitude,
            )
            self.latest_state.update_metadata(
                device_id,
                captured_ms=interval.captured_ms,
                metadata=metadata.raw_metadata,
            )
