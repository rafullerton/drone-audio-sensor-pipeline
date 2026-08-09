"""Transactional hourly publication: atomic pointer, retry, and overlap safety."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.cosmos.exceptions import CosmosAccessConditionFailedError

import archiver.blobstore as blobstore_module
from archiver.blobstore import (
    ArchivedRevisionRehydrating,
    BlobStore,
    HourCommitConflict,
    HourCommitCorrupt,
)
from archiver.catalog import AudioCatalog
from archiver.config import Config
from archiver.packager import (
    Burst,
    HourBucket,
    SemanticBurstConflict,
    SemanticBurstIdentityError,
    package,
    pcm_sha256,
)

_SR = 8000
_HOUR = "2026/08/08/12"


class _Downloader:
    def __init__(self, data, etag):
        self._data = data
        self.properties = SimpleNamespace(etag=etag)

    def readall(self):
        return self._data

    def chunks(self):
        yield self._data


def test_bounded_download_rejects_declared_oversize_before_retaining_bytes():
    class Downloader:
        properties = SimpleNamespace(etag='"v1"', size=9)

        @staticmethod
        def readall():
            raise AssertionError("oversized response reached readall")

        @staticmethod
        def chunks():
            raise AssertionError("oversized response reached chunks")

    container = SimpleNamespace(download_blob=lambda _name: Downloader())

    with pytest.raises(HourCommitCorrupt, match="bounded download limit"):
        BlobStore._download(container, "large.flac", max_bytes=8)


def test_bounded_download_stops_unknown_length_stream_at_limit():
    class Downloader:
        properties = SimpleNamespace(etag='"v1"')

        @staticmethod
        def readall():
            raise AssertionError("chunked response reached readall")

        @staticmethod
        def chunks():
            yield b"1234"
            yield b"56789"

    container = SimpleNamespace(download_blob=lambda _name: Downloader())

    with pytest.raises(HourCommitCorrupt, match="bounded download limit"):
        BlobStore._download(container, "large.flac", max_bytes=8)


class _BlobClient:
    def __init__(self, container, name):
        self.container = container
        self.name = name

    def upload_blob(self, data, **kwargs):
        return self.container.upload_blob(name=self.name, data=data, **kwargs)

    def get_blob_properties(self):
        with self.container.lock:
            try:
                rec = self.container.blobs[self.name]
            except KeyError as exc:
                raise ResourceNotFoundError("missing") from exc
            return SimpleNamespace(
                etag=rec["etag"],
                size=len(rec["data"]),
                metadata=rec.get("metadata") or {},
                blob_tier=rec.get("tier"),
                archive_status=rec.get("archive_status"),
            )

    def download_blob(self, **kwargs):
        return self.container.download_blob(self.name, **kwargs)

    def set_blob_metadata(self, metadata, etag=None, match_condition=None):
        del match_condition
        with self.container.lock:
            try:
                rec = self.container.blobs[self.name]
            except KeyError as exc:
                raise ResourceNotFoundError("missing") from exc
            if etag is not None and rec["etag"] != etag:
                raise ResourceModifiedError("etag mismatch")
            self.container._version += 1
            rec["metadata"] = dict(metadata)
            rec["etag"] = f'"v{self.container._version}"'

    def set_standard_blob_tier(self, tier, *, rehydrate_priority=None):
        with self.container.lock:
            try:
                rec = self.container.blobs[self.name]
            except KeyError as exc:
                raise ResourceNotFoundError("missing") from exc
            tier_name = str(getattr(tier, "value", tier))
            priority = str(getattr(rehydrate_priority, "value", rehydrate_priority))
            self.container.tier_calls.append((self.name, tier_name, priority))
            if str(rec.get("tier", "")).lower() == "archive":
                rec["archive_status"] = f"rehydrate-pending-to-{tier_name.lower()}"


class _Container:
    """Thread-safe Azure subset with real overwrite/ETag preconditions."""

    def __init__(self):
        self.blobs = {}
        self.lock = threading.RLock()
        self._version = 0
        self.fail_once_name = None
        self.download_order = []
        self.tier_calls = []

    def get_blob_client(self, name):
        return _BlobClient(self, name)

    def upload_blob(self, *, name, data, overwrite=False, etag=None,
                    match_condition=None, **kwargs):
        del match_condition
        with self.lock:
            if self.fail_once_name == name:
                self.fail_once_name = None
                raise RuntimeError("injected manifest publication failure")
            old = self.blobs.get(name)
            if old is not None and not overwrite:
                raise ResourceExistsError("already exists")
            if etag is not None and (old is None or old["etag"] != etag):
                raise ResourceModifiedError("etag mismatch")
            self._version += 1
            value = data.encode() if isinstance(data, str) else bytes(data)
            raw_tier = kwargs.get("standard_blob_tier") or "Hot"
            tier = str(getattr(raw_tier, "value", raw_tier))
            self.blobs[name] = {
                "data": value,
                "etag": f'"v{self._version}"',
                "tags": kwargs.get("tags"),
                "metadata": kwargs.get("metadata"),
                "tier": tier,
                "archive_status": None,
            }
            return {"etag": self.blobs[name]["etag"]}

    def download_blob(self, name, offset=None, length=None, etag=None,
                      match_condition=None):
        del match_condition
        with self.lock:
            self.download_order.append(name)
            try:
                rec = self.blobs[name]
            except KeyError as exc:
                raise ResourceNotFoundError("missing") from exc
            if str(rec.get("tier", "")).lower() == "archive":
                exc = HttpResponseError("blob is archived")
                exc.error_code = "BlobArchived"
                raise exc
            if etag is not None and rec["etag"] != etag:
                raise ResourceModifiedError("etag mismatch")
            start = 0 if offset is None else offset
            end = None if length is None else start + length
            return _Downloader(rec["data"][start:end], rec["etag"])

    def delete_blob(self, name, etag=None, match_condition=None):
        del match_condition
        with self.lock:
            if name not in self.blobs:
                raise ResourceNotFoundError("missing")
            if etag is not None and self.blobs[name]["etag"] != etag:
                raise ResourceModifiedError("etag mismatch")
            del self.blobs[name]

    def complete_rehydration(self, name, tier="Cool"):
        with self.lock:
            self.blobs[name]["tier"] = tier
            self.blobs[name]["archive_status"] = None

    def list_blobs(self, name_starts_with="", include=None):
        del include
        with self.lock:
            return [
                SimpleNamespace(name=name, metadata=rec.get("metadata"))
                for name, rec in sorted(self.blobs.items())
                if name.startswith(name_starts_with)
            ]


class _Service:
    def __init__(self, container):
        self.container = container

    def get_container_client(self, name):
        del name
        return self.container


class _Lease:
    """Fake BlobLeaseClient shared by every BlobStore replica."""

    _guard = threading.Lock()
    _locks = {}

    def __init__(self, blob_client):
        self._key = (id(blob_client.container), blob_client.name)
        with self._guard:
            self._lock = self._locks.setdefault(self._key, threading.Lock())
        self._held = False

    def acquire(self, lease_duration=-1):
        del lease_duration
        if not self._lock.acquire(blocking=False):
            exc = ResourceExistsError("lease already present")
            exc.error_code = "LeaseAlreadyPresent"
            raise exc
        self._held = True

    def renew(self):
        assert self._held

    def release(self):
        if self._held:
            self._held = False
            self._lock.release()


@pytest.fixture(autouse=True)
def _fake_lease(monkeypatch):
    monkeypatch.setattr(blobstore_module, "BlobLeaseClient", _Lease)


def _store(container):
    cfg = Config()
    cfg.blob.container = "audio"
    store = BlobStore(cfg)
    store._svc = _Service(container)
    return store


def _candidate(seq, captured_ms, value, *, sample_rate=_SR):
    burst_buf = io.BytesIO()
    sf.write(
        burst_buf, np.full(sample_rate, value, dtype=np.int16), sample_rate,
        format="FLAC", subtype="PCM_16",
    )
    burst = Burst(
        device_id="DEV", origin="prod", seq=seq, captured_ms=captured_ms,
        sample_rate=sample_rate, site="S", flac=burst_buf.getvalue(),
    )
    bucket = HourBucket(
        device_id="DEV", origin="prod", hour_key=_HOUR,
        opened_monotonic=0.0, sample_rate=sample_rate, site="S",
    )
    bucket.add(burst, msg_id=f"{seq}-0".encode())
    return package(bucket)


def _samples(flac):
    pcm, sr = sf.read(io.BytesIO(flac), dtype="int16")
    assert sr == _SR
    return len(pcm)


def test_clock_hour_partition_marker_returns_first_writer_across_key_families():
    container = _Container()
    store = _store(container)

    first = store.claim_partition_layout(
        origin="prod",
        device_id="DEV",
        clock_hour_key="2026/08/07/10",
        window_seconds=3600,
    )
    retry = store.claim_partition_layout(
        origin="prod",
        device_id="DEV",
        clock_hour_key="2026/08/07/10",
        window_seconds=3600,
    )

    assert first == retry == 3600
    winner = store.claim_partition_layout(
        origin="prod",
        device_id="DEV",
        clock_hour_key="2026/08/07/10",
        window_seconds=900,
    )
    assert winner == 3600
    marker_names = [name for name in container.blobs if name.endswith(".partition.json")]
    assert marker_names == [
        "manifests/prod/DEV/2026/08/07/10.partition.json"
    ]


def test_failure_after_flac_stage_rolls_exact_8000_candidate_forward():
    """Regression for the observed 8k -> 16k partial-publication retry."""
    container = _Container()
    store = _store(container)
    flac, manifest = _candidate(1, 1_723_120_000_000, 11)
    manifest_name = "manifests/prod/DEV/2026/08/08/12.manifest.json"
    container.fail_once_name = manifest_name

    with pytest.raises(RuntimeError, match="injected manifest"):
        store.commit_hour(
            origin="prod", device_id="DEV", hour_key=_HOUR,
            flac=flac, manifest=manifest, site="S",
        )

    # The immutable audio and durable pending transaction exist, but without the
    # one manifest-pointer CAS there is deliberately no committed hour.
    assert manifest_name not in container.blobs
    assert any(".revisions/" in name for name in container.blobs)
    assert f"{manifest_name}.pending.json" in container.blobs
    assert store.read_hour(origin="prod", device_id="DEV", hour_key=_HOUR) is None

    committed = store.commit_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR,
        flac=flac, manifest=manifest, site="S",
    )
    assert _samples(committed.flac) == 8000
    assert committed.manifest["burst_count"] == 1
    assert committed.manifest["total_samples"] == 8000
    assert f"{manifest_name}.pending.json" not in container.blobs

    read_flac, read_manifest = store.read_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR
    )
    assert _samples(read_flac) == 8000
    assert read_manifest["burst_count"] == 1
    assert read_manifest["total_samples"] == 8000


def test_wrong_bytes_at_content_address_fail_before_manifest_or_catalog_mutation():
    container = _Container()
    store = _store(container)
    flac, manifest = _candidate(1, 1_723_120_000_000, 10)
    digest = hashlib.sha256(flac).hexdigest()
    revision_name = f"prod/DEV/{_HOUR}.revisions/{digest}.flac"
    manifest_name = f"manifests/prod/DEV/{_HOUR}.manifest.json"
    pending_name = f"{manifest_name}.pending.json"
    container.upload_blob(
        name=revision_name,
        data=b"wrong bytes under the candidate hash name",
        overwrite=False,
    )
    catalog_calls = []

    with pytest.raises(HourCommitCorrupt, match="staged revision"):
        store.commit_hour(
            origin="prod",
            device_id="DEV",
            hour_key=_HOUR,
            flac=flac,
            manifest=manifest,
            site="S",
            on_committed=catalog_calls.append,
        )

    assert container.blobs[revision_name]["data"] != flac
    assert manifest_name not in container.blobs
    assert pending_name not in container.blobs
    assert catalog_calls == []


def test_revision_verification_streams_etag_fenced_four_mib_ranges():
    container = _Container()
    payload = b"a" * (9 * 1024 * 1024 + 17)
    name = "prod/DEV/large.revisions/verified.flac"
    container.upload_blob(name=name, data=payload, overwrite=False)
    requested_ranges = []
    original_download = container.download_blob

    def record_download(blob_name, **kwargs):
        requested_ranges.append((kwargs.get("offset"), kwargs.get("length")))
        return original_download(blob_name, **kwargs)

    container.download_blob = record_download
    retained, etag = BlobStore._verify_revision(
        container,
        name,
        expected_sha256=hashlib.sha256(payload).hexdigest(),
        expected_bytes=len(payload),
    )

    assert retained is None
    assert etag
    assert requested_ranges == [
        (0, 4 * 1024 * 1024),
        (4 * 1024 * 1024, 4 * 1024 * 1024),
        (8 * 1024 * 1024, 1024 * 1024 + 17),
    ]


def test_ordinary_duplicate_reflush_refreshes_enrichment_metadata():
    container = _Container()
    store = _store(container)
    flac, manifest = _candidate(1, 1_723_120_000_000, 11)
    store.commit_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR,
        flac=flac, manifest=manifest, site="S",
    )

    refreshed = store.commit_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR,
        flac=flac, manifest=manifest, site="S",
        enrich=lambda doc: {**doc, "soh_refresh": "present"},
    )

    assert refreshed.manifest["soh_refresh"] == "present"
    assert refreshed.manifest["flush_count"] == 2
    assert refreshed.manifest["total_samples"] == 8000


def test_archived_commit_requests_one_bounded_rehydrate_before_any_manifest_cas():
    container = _Container()
    store = _store(container)
    flac, manifest = _candidate(1, 1_723_120_000_000, 11)
    committed = store.commit_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR,
        flac=flac, manifest=manifest, site="S",
    )
    manifest_name = f"manifests/prod/DEV/{_HOUR}.manifest.json"
    revision_name = committed.manifest["_archive_commit"]["audio_blob"]
    container.blobs[revision_name]["tier"] = "Archive"
    before_manifest = copy.deepcopy(container.blobs[manifest_name])
    before_names = set(container.blobs)
    catalog_calls = []

    for _ in range(2):
        with pytest.raises(
            ArchivedRevisionRehydrating, match="Azure rehydrates it to Cool"
        ):
            store.commit_hour(
                origin="prod", device_id="DEV", hour_key=_HOUR,
                flac=flac, manifest=manifest, site="S",
                on_committed=catalog_calls.append,
            )

    assert container.tier_calls == [(revision_name, "Cool", "Standard")]
    assert container.blobs[manifest_name] == before_manifest
    assert set(container.blobs) == before_names
    assert not any(name.endswith(".pending.json") for name in container.blobs)
    assert catalog_calls == []

    container.complete_rehydration(revision_name)
    retried = store.commit_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR,
        flac=flac, manifest=manifest, site="S",
        on_committed=catalog_calls.append,
    )
    assert retried.blob_tier == "Cool"
    assert catalog_calls[-1].blob_tier == "Cool"


def test_sample_rate_change_fails_before_staging_and_preserves_canonical_hour():
    container = _Container()
    store = _store(container)
    existing_flac, existing_manifest = _candidate(
        1, 1_723_120_000_000, 11
    )
    committed = store.commit_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR,
        flac=existing_flac, manifest=existing_manifest, site="S",
    )
    before = copy.deepcopy(container.blobs)
    incoming_flac, incoming_manifest = _candidate(
        2, 1_723_120_005_000, 22, sample_rate=16_000,
    )

    with pytest.raises(
        SemanticBurstIdentityError,
        match="sample-rate conflict: existing=8000, incoming=16000, bucket=16000",
    ):
        store.commit_hour(
            origin="prod", device_id="DEV", hour_key=_HOUR,
            flac=incoming_flac, manifest=incoming_manifest, site="S",
        )

    # No pending transaction, immutable revision, or manifest ETag was changed.
    assert container.blobs == before
    reread_flac, reread_manifest = store.read_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR,
    )
    assert reread_flac == committed.flac
    assert reread_manifest == committed.manifest
    with sf.SoundFile(io.BytesIO(reread_flac)) as archive:
        assert archive.samplerate == _SR
        assert archive.frames == _SR


def test_manifestless_legacy_flac_is_not_unproven_merge_input():
    """The old FLAC-success/manifest-failure state cannot double on migration."""
    container = _Container()
    store = _store(container)
    flac, manifest = _candidate(1, 1_723_120_000_000, 12)
    orphan = "prod/DEV/2026/08/08/12.flac"
    container.upload_blob(name=orphan, data=flac, overwrite=False)

    committed = store.commit_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR,
        flac=flac, manifest=manifest, site="S",
    )
    assert _samples(committed.flac) == 8000
    assert committed.manifest["burst_count"] == 1
    assert committed.manifest["total_samples"] == 8000
    assert orphan in container.blobs  # quarantined in place; never used as proof


def test_legacy_flac_first_failure_trims_to_manifest_before_retry():
    """Exact old failure: 16k FLAC + manifest committing only the first 8k."""
    container = _Container()
    store = _store(container)
    flac, manifest = _candidate(1, 1_723_120_000_000, 13)
    pcm, _ = sf.read(io.BytesIO(flac), dtype="int16")
    doubled_buf = io.BytesIO()
    sf.write(
        doubled_buf, np.concatenate([pcm, pcm]), _SR,
        format="FLAC", subtype="PCM_16",
    )
    container.upload_blob(
        name="prod/DEV/2026/08/08/12.flac",
        data=doubled_buf.getvalue(), overwrite=False,
    )
    container.upload_blob(
        name="manifests/prod/DEV/2026/08/08/12.manifest.json",
        data=json.dumps(manifest).encode(), overwrite=False,
    )

    committed = store.commit_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR,
        flac=flac, manifest=manifest, site="S",
    )
    assert _samples(committed.flac) == 8000
    assert committed.manifest["burst_count"] == 1
    assert committed.manifest["total_samples"] == 8000
    assert ".revisions/" in committed.blob_path


def test_overlapping_replicas_commit_union_not_last_writer_wins():
    container = _Container()
    first = _store(container)
    second = _store(container)
    f1, m1 = _candidate(1, 1_723_120_000_000, 21)
    f2, m2 = _candidate(2, 1_723_120_005_000, 22)
    start = threading.Barrier(2)
    catalog = {}
    catalog_lock = threading.Lock()

    def commit(store, flac, manifest):
        start.wait()

        def hold_lease(m):
            time.sleep(0.05)  # make revision overlap deterministic
            return m

        def index_under_lease(result):
            # If this callback ran after lease release, the first one could stall
            # here while the union commits/indexes, then regress the stable row.
            if result.manifest["burst_count"] == 1:
                time.sleep(0.05)
            with catalog_lock:
                catalog["blob_path"] = result.blob_path
                catalog["burst_count"] = result.manifest["burst_count"]

        return store.commit_hour(
            origin="prod", device_id="DEV", hour_key=_HOUR,
            flac=flac, manifest=manifest, site="S", enrich=hold_lease,
            on_committed=index_under_lease,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(commit, first, f1, m1)
        b = pool.submit(commit, second, f2, m2)
        results = [a.result(), b.result()]

    flac, manifest = first.read_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR
    )
    assert _samples(flac) == 16000
    assert manifest["total_samples"] == 16000
    assert manifest["burst_count"] == 2
    assert sorted(entry["seq"] for entry in manifest["bursts"]) == [1, 2]
    assert catalog == {
        "blob_path": f'audio/{manifest["_archive_commit"]["audio_blob"]}',
        "burst_count": 2,
    }
    # Each generation gets a revision path, but both map to one stable Cosmos id.
    assert len({r.catalog_id_path for r in results}) == 1
    assert results[0].catalog_id_path == "audio/prod/DEV/2026/08/08/12.flac"


def test_reader_follows_manifest_pointer_not_a_newer_orphan_revision():
    container = _Container()
    store = _store(container)
    f1, m1 = _candidate(1, 1_723_120_000_000, 31)
    committed = store.commit_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR,
        flac=f1, manifest=m1, site="S",
    )
    orphan_name = "prod/DEV/2026/08/08/12.revisions/orphan.flac"
    container.upload_blob(name=orphan_name, data=b"not committed", overwrite=False)
    container.download_order.clear()

    flac, manifest = store.read_hour(
        origin="prod", device_id="DEV", hour_key=_HOUR
    )
    assert flac == committed.flac
    assert manifest["_archive_commit"]["audio_blob"] != orphan_name
    assert container.download_order[0].startswith("manifests/")
    revision = manifest["_archive_commit"]["audio_blob"]
    assert container.blobs[revision]["tags"]["archive_sha"] == (
        manifest["_archive_commit"]["audio_sha256"]
    )


def test_trimmed_ref_proof_downloads_only_matching_outbox_blob():
    container = _Container()
    store = _store(container)
    for i in range(500):
        container.upload_blob(
            name=f"outbox/prod/DEV/{i}.flac", data=b"audio", overwrite=False,
            metadata={
                "msg_id": f"{i}-0", "src_stream": "audio_bursts_owa",
            },
        )
    target = "outbox/prod/DEV/499.flac"
    container.download_order.clear()

    found = store.durable_outbox_msg_ids(
        stream_key="audio_bursts_owa", msg_ids=[b"499-0"],
        default_stream="audio_bursts",
    )

    assert found == {"499-0"}
    assert container.download_order == [target]


def test_outbox_key_includes_stream_identity_for_stream_local_redis_ids():
    """Equal Redis ids on the main/segment/hold rings must not overwrite."""
    container = _Container()
    store = _store(container)
    common = {
        "origin": "prod",
        "device_id": "DEV",
        "seq": 7,
        "captured_ms": 1_723_120_000_000,
        "msg_id": "1723120000000-0",
        "flac": b"audio",
        "sample_rate": _SR,
        "site": "S",
        "codec": "flac",
        "bypass_voice": True,
    }

    main_name = store.write_outbox(**common, src_stream="audio_bursts")
    segment_name = store.write_outbox(**common, src_stream="audio_segments")

    assert main_name != segment_name
    assert set(container.blobs) == {main_name, segment_name}
    assert container.blobs[main_name]["metadata"]["src_stream"] == "audio_bursts"
    assert (
        container.blobs[segment_name]["metadata"]["src_stream"]
        == "audio_segments"
    )
    assert store.durable_outbox_msg_ids(
        stream_key="audio_bursts",
        msg_ids=[common["msg_id"]],
        default_stream="audio_bursts",
    ) == {common["msg_id"]}
    assert store.durable_outbox_msg_ids(
        stream_key="audio_segments",
        msg_ids=[common["msg_id"]],
        default_stream="audio_bursts",
    ) == {common["msg_id"]}


def test_semantic_outbox_reuses_burst_object_and_tracks_all_redis_ids():
    container = _Container()
    store = _store(container)
    samples = np.full(_SR, 61, dtype=np.int16)
    encoded = io.BytesIO()
    sf.write(encoded, samples, _SR, format="FLAC", subtype="PCM_16")
    source_a = hashlib.sha256(b"recording-1").hexdigest()
    source_b = hashlib.sha256(b"repacked-recording-1").hexdigest()
    interval_key = hashlib.sha256(b"DEV/ch1/0-8000").hexdigest()
    digest = pcm_sha256(samples)
    burst_id = hashlib.sha256(f"{interval_key}|{digest}".encode()).hexdigest()
    common = {
        "origin": "prod", "device_id": "DEV", "flac": encoded.getvalue(),
        "sample_rate": _SR, "site": "S", "codec": "flac",
        "bypass_voice": True, "src_stream": "audio_bursts_owa",
        "source_id": source_a, "interval_key": interval_key,
        "pcm_sha256": digest, "burst_id": burst_id,
        "epoch_start_sample": _SR, "timebase_hz": _SR,
    }

    first = store.write_outbox(
        **common, seq=1, captured_ms=1_000, msg_id="1000-0",
    )
    retry_common = {**common, "source_id": source_b}
    retry = store.write_outbox(
        **retry_common, seq=99, captured_ms=1_000, msg_id="6000-0",
    )

    assert retry == first
    assert list(name for name in container.blobs if "_burst-" in name) == [first]
    assert set(container.blobs[first]["metadata"]["msg_ids"].split(",")) == {
        "1000-0", "6000-0",
    }
    assert set(container.blobs[first]["metadata"]["source_ids"].split(",")) == {
        source_a, source_b,
    }
    assert store.durable_outbox_msg_ids(
        stream_key="audio_bursts_owa", msg_ids=[b"1000-0", b"6000-0"],
        default_stream="audio_bursts",
    ) == {"1000-0", "6000-0"}
    (recovered,) = list(store.recover_outbox())
    assert recovered["source_id"] == source_a
    assert set(recovered["source_ids"]) == {source_a, source_b}
    assert recovered["interval_key"] == interval_key
    assert recovered["pcm_sha256"] == common["pcm_sha256"]
    assert recovered["burst_id"] == burst_id
    assert recovered["epoch_start_sample"] == _SR
    assert recovered["timebase_hz"] == _SR
    assert container.blobs[first]["metadata"]["epoch_start_sample"] == str(_SR)
    assert container.blobs[first]["metadata"]["timebase_hz"] == str(_SR)

    with pytest.raises(SemanticBurstConflict, match="range conflict"):
        store.write_outbox(
            **common, seq=100, captured_ms=2_000, msg_id="7000-0",
        )

    store.delete_outbox([first], {first: {source_a}})
    assert first in container.blobs
    store.delete_outbox([first], {first: {source_a, source_b}})
    assert first not in container.blobs


def test_opaque_blob_source_id_uses_recoverable_universal_outbox_metadata():
    container = _Container()
    store = _store(container)
    opaque = 'govaccount/inbound/folder/source.zip@"etag-7"'

    name = store.write_outbox(
        origin="prod", device_id="DEV", seq=1, captured_ms=1_000,
        msg_id="1000-0", flac=b"\x01\x00" * 8, sample_rate=_SR,
        site="S", codec="pcm16", bypass_voice=True,
        src_stream="audio_bursts_owa", source_id=opaque,
    )

    assert container.blobs[name]["metadata"]["source_id"] == ""
    (recovered,) = list(store.recover_outbox())
    assert recovered["source_id"] == ""
    assert recovered["source_ids"] == []


def test_catalog_revision_updates_one_stable_hour_document():
    class CatalogContainer:
        def __init__(self):
            self.docs = {}

        def upsert_item(self, doc):
            self.docs[doc["id"]] = doc

    cfg = Config()
    catalog = AudioCatalog(cfg)
    catalog._active = True
    catalog._container = CatalogContainer()
    _, manifest = _candidate(1, 1_723_120_000_000, 41)
    logical = "audio/prod/DEV/2026/08/08/12.flac"
    for revision in ("aaa", "bbb"):
        catalog.upsert(
            manifest,
            blob_path=f"audio/prod/DEV/2026/08/08/12.revisions/{revision}.flac",
            catalog_id_path=logical,
            origin="prod", flac_tier="Hot", size_bytes=123,
        )

    assert len(catalog._container.docs) == 1
    (doc,) = catalog._container.docs.values()
    assert doc["catalog_id_path"] == logical
    assert doc["blob_path"].endswith("/bbb.flac")


def test_catalog_cas_does_not_regress_after_manifest_supersedes_callback():
    class FencedContainer:
        def __init__(self):
            self.doc = {
                "id": "audio_prod_DEV_2026_08_08_12.flac",
                "device_id": "DEV",
                "blob_path": "audio/prod/DEV/newer.flac",
                "_etag": '"catalog-v1"',
            }
            self.replace_calls = 0

        def read_item(self, *, item, partition_key):
            assert item == self.doc["id"]
            assert partition_key == "DEV"
            return dict(self.doc)

        def replace_item(self, **_kwargs):
            self.replace_calls += 1

        def create_item(self, _doc):
            raise AssertionError("stable row already exists")

    cfg = Config()
    catalog = AudioCatalog(cfg)
    catalog._active = True
    catalog._container = FencedContainer()
    _, manifest = _candidate(1, 1_723_120_000_000, 51)

    catalog.upsert(
        manifest,
        blob_path="audio/prod/DEV/older.flac",
        catalog_id_path="audio/prod/DEV/2026/08/08/12.flac",
        origin="prod", flac_tier="Hot", size_bytes=123,
        is_current=lambda: False,
    )

    assert catalog._container.doc["blob_path"].endswith("/newer.flac")
    assert catalog._container.replace_calls == 0


def test_catalog_cas_rechecks_manifest_after_conditional_conflict():
    class RacingContainer:
        def __init__(self):
            self.doc = {
                "id": "audio_prod_DEV_2026_08_08_12.flac",
                "device_id": "DEV", "blob_path": "audio/prod/DEV/base.flac",
                "_etag": '"catalog-v1"',
            }
            self.replace_calls = 0

        def read_item(self, *, item, partition_key):
            return dict(self.doc)

        def replace_item(self, **_kwargs):
            self.replace_calls += 1
            # A newer manifest callback wins after the stale writer's current
            # check but before its conditional replace.
            self.doc = {**self.doc, "blob_path": "audio/prod/DEV/newer.flac",
                        "_etag": '"catalog-v2"'}
            raise CosmosAccessConditionFailedError(status_code=412, message="lost CAS")

        def create_item(self, _doc):
            raise AssertionError("stable row already exists")

    current_checks = iter([True, False])
    cfg = Config()
    catalog = AudioCatalog(cfg)
    catalog._active = True
    catalog._container = RacingContainer()
    _, manifest = _candidate(1, 1_723_120_000_000, 52)

    catalog.upsert(
        manifest,
        blob_path="audio/prod/DEV/older.flac",
        catalog_id_path="audio/prod/DEV/2026/08/08/12.flac",
        origin="prod", flac_tier="Hot", size_bytes=123,
        is_current=lambda: next(current_checks),
    )

    assert catalog._container.doc["blob_path"].endswith("/newer.flac")
    assert catalog._container.replace_calls == 1
