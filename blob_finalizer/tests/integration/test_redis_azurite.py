"""Real Redis + Azurite restart/recovery integration.

Set ``FINALIZER_TEST_AZURITE_CONNECTION_STRING`` and
``FINALIZER_TEST_REDIS_URL`` to enable. CI provides both services.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import uuid
import zipfile
from dataclasses import dataclass
from types import SimpleNamespace

import numpy as np
import pytest
import redis
import soundfile as sf
from azure.storage.blob import BlobServiceClient

from archiver.blobstore import BlobStore
from archiver.config import Config as ArchiverConfig
from archiver.publisher import ArchivePublisher
from blob_finalizer.admission import LiveAdmissionController
from blob_finalizer.config import SourceConfig
from blob_finalizer.cleanup import CanonicalCleanupVerifier
from blob_finalizer.finalizer import BlobFinalizer
from blob_finalizer.ledger import MemoryDocumentStore, SourceLedger
from blob_finalizer.models import SourceRef
from blob_finalizer.recovery import RecoveryStore, checksum_blob_name
from blob_finalizer.runtime import FinalizerConfig, FinalizerMode
from blob_finalizer.source import GovMetadataResolver, stream_download


AZURITE = os.environ.get("FINALIZER_TEST_AZURITE_CONNECTION_STRING", "")
REDIS_URL = os.environ.get("FINALIZER_TEST_REDIS_URL", "")
pytestmark = pytest.mark.skipif(
    not AZURITE or not REDIS_URL,
    reason="real Redis/Azurite integration services are not configured",
)


@dataclass
class MutableClock:
    value: int

    def __call__(self) -> int:
        return self.value


class CatalogDiscoveryIndex:
    """Strict fake only for Cosmos; Blob and Redis remain real SDK services."""

    def __init__(self) -> None:
        self.soh: dict[str, list[dict]] = {}
        self.documents: dict[str, dict] = {}
        self._etag = 0

    def write_soh_history(self, device_id, soh, *, strict=False):
        assert strict
        record = dict(soh)
        record_id = f"{device_id}:{record['captured_ms']}"
        record.update(id=record_id, device_id=device_id)
        existing = self.soh.setdefault(device_id, [])
        self._etag += 1
        record["_etag"] = f'"soh-{self._etag}"'
        for index, item in enumerate(existing):
            if item["id"] == record_id:
                existing[index] = record
                break
        else:
            existing.append(record)
        existing.sort(key=lambda item: item["captured_ms"])
        return record_id

    def read_soh_window(self, device_id, start_ms, end_ms, *, strict=False):
        assert strict
        return [
            {key: value for key, value in item.items() if not key.startswith("_")}
            for item in self.soh.get(device_id, [])
            if start_ms <= item["captured_ms"] <= end_ms
        ]

    def upsert(self, manifest, **kwargs):
        assert kwargs["strict"]
        assert kwargs["is_current"]()
        key = kwargs["catalog_id_path"]
        self._etag += 1
        self.documents[key] = {
            "id": key.translate({ord(char): "_" for char in "/\\?#"}),
            "catalog_id_path": key,
            "blob_path": kwargs["blob_path"],
            "device_id": manifest["device_id"],
            "origin": kwargs["origin"],
            "hour": manifest["hour"],
            "size_bytes": kwargs["size_bytes"],
            "sample_rate": manifest["sample_rate"],
            "burst_count": manifest["burst_count"],
            "first_captured_ms": manifest["first_captured_ms"],
            "last_captured_ms": manifest["last_captured_ms"],
            "archive_transaction_id": manifest["_archive_commit"]["transaction_id"],
            "_etag": f'"catalog-{self._etag}"',
        }
        return True

    def read_archive_entry(
        self, device_id, catalog_id_path, *, strict=False
    ):
        assert strict
        document = self.documents[catalog_id_path]
        assert document["device_id"] == device_id
        return dict(document)

    def read_soh_history_record(self, device_id, record_id, *, strict=False):
        assert strict
        return next(
            dict(item)
            for item in self.soh[device_id]
            if item["id"] == record_id
        )

    def partition_keys_for_hour(
        self, device_id, clock_hour_key, *, origin, strict=False
    ):
        assert strict
        return tuple(sorted(
            document["hour"]
            for document in self.documents.values()
            if document["device_id"] == device_id
            and document["origin"] == origin
            and (
                document["hour"] == clock_hour_key
                or document["hour"].startswith(clock_hour_key + "-")
            )
        ))

    def enroll_token_device(self, *_args):
        return None


class NoVoice:
    @staticmethod
    def score(_pcm, _sample_rate):
        return SimpleNamespace(voice_score=0.0)


class CrashOnSecondHour:
    def __init__(self, publisher) -> None:
        self.publisher = publisher
        self.calls = 0

    def publish_hour(self, bucket):
        self.calls += 1
        if self.calls == 2:
            raise RuntimeError("injected worker crash after first real hour commit")
        return self.publisher.publish_hour(bucket)

    def manifest_path_for(self, bucket):
        return self.publisher.manifest_path_for(bucket)

    def partition_keys_for_hour(self, device_id, clock_hour_key, *, origin):
        return self.publisher.partition_keys_for_hour(
            device_id, clock_hour_key, origin=origin
        )

    def resolve_partition_window(self, **kwargs):
        return self.publisher.resolve_partition_window(**kwargs)


def _source_zip(*, captured_ms: int, sample_rate: int = 100, channels: int = 2):
    # Two hours is intentionally much larger than the decoder's five-second
    # block, while a low test sample rate keeps CI fast. Random PCM avoids a ZIP
    # bomb-like compression ratio and exercises real FLAC packaging.
    frames = 2 * 60 * 60 * sample_rate
    rng = np.random.default_rng(20260808)
    pcm = rng.integers(-20_000, 20_001, size=(frames, channels), dtype=np.int16)
    wav = io.BytesIO()
    sf.write(wav, pcm, sample_rate, format="WAV", subtype="PCM_16")
    metadata = {
        "device_id": "INT-GOV",
        "group": "HI",
        "captured_ms": captured_ms,
        "sample_rate": sample_rate,
        "location": {"latitude": 21.3, "longitude": -157.8, "altitude": 4},
        "soh": {"battery_percent": 87, "temperature_c": 23.5},
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("packet.json", json.dumps(metadata))
        archive.writestr("packet.wav", wav.getvalue())
    return output.getvalue()


def _finalizer(
    *,
    clock,
    store,
    publisher,
    catalog,
    admission,
    recovery,
):
    ledger = SourceLedger(store, clock_ms=clock)
    config = FinalizerConfig(
        mode=FinalizerMode.ACTIVE,
        source_allowlist=("gov-integration",),
        redis_rate_per_second=100_000,
        redis_batch_size=10_000,
        redis_max_inflight=8,
        worker_lease_ms=1_000,
        archive_hole_window_seconds=3600,
        archive_non_owa_hole_window_seconds=3600,
    )
    return BlobFinalizer(
        config,
        SourceConfig(),
        ledger=ledger,
        publisher=publisher,
        soh_store=catalog,
        voice=NoVoice(),
        admission=admission,
        recovery=recovery,
        resolver=GovMetadataResolver(),
        clock_ms=clock,
    ), ledger


def test_mixed_age_restart_reconciles_canonical_catalog_redis_and_raw_recovery():
    suffix = uuid.uuid4().hex[:12]
    names = {
        "landing": f"landing-{suffix}",
        "audio": f"audio-{suffix}",
        "recovery": f"recovery-{suffix}",
        "quarantine": f"quarantine-{suffix}",
        "delete_hold": f"delete-hold-{suffix}",
    }
    service = BlobServiceClient.from_connection_string(AZURITE)
    for name in names.values():
        service.create_container(name)

    redis_client = redis.Redis.from_url(REDIS_URL, decode_responses=False)
    redis_client.flushdb()
    seconds, micros = redis_client.time()
    now_ms = int(seconds) * 1000 + int(micros) // 1000
    # The final interval ends one second after acceptance; it remains inside the
    # documented future-skew allowance while the last 30 minutes are live.
    captured_ms = now_ms - 2 * 60 * 60 * 1000 + 1_000
    payload = _source_zip(captured_ms=captured_ms)
    landing = service.get_container_client(names["landing"])
    landing.upload_blob("drop/source.zip", payload, overwrite=False)
    properties = landing.get_blob_client("drop/source.zip").get_blob_properties()
    ref = SourceRef(
        account="devstoreaccount1",
        container=names["landing"],
        name="drop/source.zip",
        etag=properties.etag,
        uploaded_ms=now_ms,
    )

    archiver_config = ArchiverConfig()
    archiver_config.blob.connection_string = AZURITE
    archiver_config.blob.container = names["audio"]
    archiver_config.catalog.enabled = True
    archiver_config.catalog.endpoint = "strict-integration-index"
    blob_store = BlobStore(archiver_config)
    blob_store.connect()
    catalog = CatalogDiscoveryIndex()
    # Real sensors report SoH throughout a long packet. Seed each canonical
    # partition so the destructive integration path can require nonempty SoH
    # in every manifest, while the source's own exact record is still upserted
    # by the finalizer below.
    for device_id in ("INT-GOV_1", "INT-GOV_2"):
        for offset_ms in range(0, 2 * 60 * 60 * 1000 + 1, 15 * 60 * 1000):
            catalog.write_soh_history(
                device_id,
                {"captured_ms": captured_ms + offset_ms, "battery_percent": 87},
                strict=True,
            )
    publisher = ArchivePublisher(
        archiver_config,
        blob_store,
        catalog,
        require_catalog=True,
        require_soh=True,
    )
    recovery = RecoveryStore(
        service.get_container_client(names["recovery"]),
        recovery_container_name=names["recovery"],
        quarantine_container=service.get_container_client(names["quarantine"]),
        quarantine_container_name=names["quarantine"],
        delete_hold_container=service.get_container_client(names["delete_hold"]),
        delete_hold_container_name=names["delete_hold"],
    )
    admission = LiveAdmissionController(
        redis_client,
        rate_per_second=100_000,
        token_capacity=10_000,
        max_inflight=8,
        batch_size=32,
        max_wait_ms=5_000,
    )
    documents = MemoryDocumentStore()
    clock = MutableClock(now_ms)

    with stream_download(landing, ref, SourceConfig()) as downloaded:
        first, _ = _finalizer(
            clock=clock,
            store=documents,
            publisher=CrashOnSecondHour(publisher),
            catalog=catalog,
            admission=admission,
            recovery=recovery,
        )
        with pytest.raises(RuntimeError, match="injected worker crash"):
            first.process(
                downloaded, owner="worker-before-restart",
                source_alias="gov-integration",
            )
        assert list(
            service.get_container_client(names["recovery"]).list_blobs()
        ) == []

        clock.value += 2_000  # expire the first source lease
        restarted, ledger = _finalizer(
            clock=clock,
            store=documents,
            publisher=publisher,
            catalog=catalog,
            admission=admission,
            recovery=recovery,
        )
        result = restarted.process(
            downloaded, owner="worker-after-restart",
            source_alias="gov-integration",
        )
        retry = restarted.process(
            downloaded, owner="worker-after-restart",
            source_alias="gov-integration",
        )

        # Exercise the complete destructive boundary with real Blob APIs and
        # the same ledger/catalog contracts used for Cosmos in production.
        verifier = CanonicalCleanupVerifier(
            ledger=ledger,
            source_config=SourceConfig(),
            resolver=GovMetadataResolver(),
            publisher=publisher,
            voice=NoVoice(),
            voice_threshold=0.5,
        )
        cleanup = verifier.verify(downloaded, result.source_key)
        lease = ledger.acquire(result.source_key, "worker-after-restart", 60_000)
        ledger.record_cleanup_verification(
            lease,
            proof_sha256=cleanup.evidence_sha256,
            coverage_sha256=cleanup.coverage_sha256,
            source_intervals=cleanup.source_intervals,
            retained_intervals=cleanup.retained_intervals,
            retained_samples=sum(hour.retained_samples for hour in cleanup.hours),
            current_hours=[
                {
                    "identity": f"{hour.device_id}/{hour.hour_key}",
                    "device_id": hour.device_id,
                    "origin": hour.origin,
                    "hour_key": hour.hour_key,
                    "manifest_path": hour.manifest_path,
                    "catalog_id_path": hour.catalog_id_path,
                    "transaction_id": hour.transaction_id,
                    "audio_sha256": hour.audio_sha256,
                    "manifest_sha256": hour.manifest_sha256,
                    "archive_pcm_sha256": hour.archive_pcm_sha256,
                    "catalog_etag": hour.catalog_etag,
                    "catalog_document_sha256": hour.catalog_document_sha256,
                    "retained_identities_sha256": (
                        hour.retained_identities_sha256
                    ),
                    "voice_omitted_identities_sha256": (
                        hour.voice_omitted_identities_sha256
                    ),
                }
                for hour in cleanup.hours
            ],
            soh_record_ids=cleanup.soh_record_ids,
            soh_documents_sha256=cleanup.soh_documents_sha256,
        )
        hold = recovery.preserve_delete_hold(downloaded)
        lease = ledger.acquire(result.source_key, "worker-after-restart", 60_000)
        ledger.record_delete_hold(
            lease,
            container=hold.container,
            blob=hold.blob,
            etag=hold.etag,
            sha256=hold.sha256,
            bytes_verified=hold.bytes_verified,
        )
        deletion = recovery.delete_landing(
            landing,
            downloaded.ref,
            source_sha256=downloaded.sha256,
            source_size_bytes=downloaded.size_bytes,
            recovery_proof=result.recovery_proof,
            delete_hold_proof=hold,
            completion_allowed=lambda: (
                ledger.require(result.source_key).get("cleanup_verified") is True
                and ledger.require(result.source_key).get("delete_hold_verified") is True
                and verifier.refence(cleanup)
            ),
        )
        assert deletion.deleted
        lease = ledger.acquire(result.source_key, "worker-after-restart", 60_000)
        ledger.record_source_deleted(
            lease, deleted=True, already_absent=False
        )

    assert result.state == "raw_archived"
    assert result.queue_ack_allowed and retry.queue_ack_allowed
    reconciliation = ledger.reconciliation(result.source_key)
    assert reconciliation["hour_documents"] >= 2
    assert reconciliation["recovery_verified"] is True
    assert ledger.require(result.source_key)["state"] == "raw_deleted"

    redis_rows = redis_client.xrange("audio_bursts")
    assert redis_rows
    assert len(redis_rows) < 2 * 2 * 60 * 60 // 5  # historical majority bypassed Redis
    for _redis_id, fields in redis_rows:
        assert fields[b"archive_mode"] == b"blob_source"
        assert int(fields[b"captured_ms"]) + 1_800_000 >= now_ms

    audio = service.get_container_client(names["audio"])
    manifests = [
        item.name for item in audio.list_blobs(name_starts_with="manifests/prod/")
        if item.name.endswith(".manifest.json")
    ]
    assert manifests
    for name in manifests:
        manifest = json.loads(audio.download_blob(name).readall())
        assert manifest["_archive_commit"]["audio_blob"].endswith(".flac")
        assert all(
            set(entry) == {"seq", "captured_ms", "samples", "flac_bytes"}
            for entry in manifest["bursts"]
        )

    # Cosmos remains the discovery contract: one current catalog row per
    # committed device-hour, pointing only at canonical immutable FLAC.
    assert len(catalog.documents) == len(manifests)
    assert all(
        doc["blob_path"].startswith(f"{names['audio']}/prod/")
        and ".revisions/" in doc["blob_path"]
        and doc["blob_path"].endswith(".flac")
        for doc in catalog.documents.values()
    )

    recovery_blob = checksum_blob_name(hashlib.sha256(payload).hexdigest())
    recovered = service.get_container_client(names["recovery"]).download_blob(
        recovery_blob
    ).readall()
    assert hashlib.sha256(recovered).digest() == hashlib.sha256(payload).digest()
    assert not landing.get_blob_client("drop/source.zip").exists()
    held = service.get_container_client(names["delete_hold"]).download_blob(
        hold.blob
    ).readall()
    assert hashlib.sha256(held).digest() == hashlib.sha256(payload).digest()

    redis_client.flushdb()
    blob_store.close()
    service.close()
