from __future__ import annotations

import hashlib
import io
from types import SimpleNamespace

import pytest

from blob_finalizer.models import DownloadedSource, SourceRef
from blob_finalizer.recovery import (
    RecoveryConflict,
    RecoverySafetyError,
    RecoveryStore,
    checksum_blob_name,
)


class FakeAzureError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"Azure status {status_code}")
        self.status_code = status_code


class FakeDownloader:
    def __init__(self, value: bytes, *, chunk_bytes: int = 3) -> None:
        self.value = value
        self.chunk_bytes = chunk_bytes
        self.readall_called = False

    def chunks(self):
        for offset in range(0, len(self.value), self.chunk_bytes):
            yield self.value[offset : offset + self.chunk_bytes]

    def readall(self):
        self.readall_called = True
        raise AssertionError("recovery verification must stream chunks")


class FakeBlob:
    def __init__(self, container: "FakeContainer", name: str) -> None:
        self.container = container
        self.name = name

    def get_blob_properties(self):
        value = self.container.blobs.get(self.name)
        if value is None:
            raise FakeAzureError(404)
        return SimpleNamespace(
            etag=value["etag"], size=len(value["data"]), blob_tier=value["tier"]
        )

    def download_blob(self, **kwargs):
        value = self.container.blobs[self.name]
        assert kwargs["etag"] == value["etag"]
        assert kwargs["max_concurrency"] == 1
        downloader = FakeDownloader(value["data"])
        self.container.downloaders.append(downloader)
        return downloader

    def set_standard_blob_tier(self, tier, **kwargs):
        value = self.container.blobs[self.name]
        assert kwargs["etag"] == value["etag"]
        value["tier"] = tier
        self.container.tier_calls.append((self.name, tier, kwargs))


class FakeContainer:
    def __init__(self, name: str) -> None:
        self.container_name = name
        self.blobs: dict[str, dict] = {}
        self.upload_calls: list[tuple] = []
        self.downloaders: list[FakeDownloader] = []
        self.tier_calls: list[tuple] = []
        self.delete_calls: list[tuple] = []
        self._etag = 0
        self.delete_status: int | None = None

    def upload_blob(self, *, name, data, overwrite, metadata, **kwargs):
        self.upload_calls.append((name, overwrite, metadata, kwargs))
        assert overwrite is False
        if name in self.blobs:
            raise FakeAzureError(409)
        payload = data.read()
        self._etag += 1
        self.blobs[name] = {
            "data": payload,
            "etag": f'"etag-{self._etag}"',
            "metadata": metadata,
            "tier": "Hot",
        }
        return {"etag": self.blobs[name]["etag"]}

    def get_blob_client(self, name):
        return FakeBlob(self, name)

    def delete_blob(self, name, **kwargs):
        self.delete_calls.append((name, kwargs))
        if self.delete_status is not None:
            raise FakeAzureError(self.delete_status)


def source(payload: bytes = b"full-fidelity-source") -> DownloadedSource:
    ref = SourceRef(
        account="govaccount",
        container="landing",
        name="incoming/source.zip",
        etag='"landing-etag"',
        version_id="version-3",
    )
    return DownloadedSource(
        ref=ref,
        sha256=hashlib.sha256(payload).hexdigest(),
        size_bytes=len(payload),
        file=io.BytesIO(payload),
    )


def stores():
    recovery = FakeContainer("raw-recovery")
    quarantine = FakeContainer("raw-quarantine")
    store = RecoveryStore(
        recovery,
        recovery_container_name="raw-recovery",
        quarantine_container=quarantine,
        quarantine_container_name="raw-quarantine",
    )
    return store, recovery, quarantine


def test_preserve_is_immutable_checksum_addressed_and_restreams_destination():
    store, recovery, _ = stores()
    downloaded = source()
    downloaded.file.seek(4)

    proof = store.preserve(downloaded)

    assert proof.blob == checksum_blob_name(downloaded.sha256)
    assert proof.sha256 == downloaded.sha256
    assert proof.bytes_verified == downloaded.size_bytes
    assert proof.etag == '"etag-1"'
    assert proof.purpose == "recovery"
    assert downloaded.file.tell() == 4
    assert recovery.blobs[proof.blob]["data"] == b"full-fidelity-source"
    assert recovery.upload_calls[0][1] is False
    assert recovery.blobs[proof.blob]["metadata"]["retention"] == (
        "restricted-no-age-delete"
    )
    assert all(not item.readall_called for item in recovery.downloaders)

    # Idempotent retry reuses and re-verifies; it never overwrites.
    retry = store.preserve(downloaded)
    assert retry == proof
    assert len(recovery.upload_calls) == 2
    assert recovery.blobs[proof.blob]["etag"] == '"etag-1"'


def test_existing_different_content_at_checksum_path_is_never_overwritten():
    store, recovery, _ = stores()
    downloaded = source(b"expected")
    name = checksum_blob_name(downloaded.sha256)
    recovery.blobs[name] = {
        "data": b"corrupt!",
        "etag": '"unexpected"',
        "metadata": {},
        "tier": "Hot",
    }

    with pytest.raises(RecoveryConflict):
        store.preserve(downloaded)

    assert recovery.blobs[name]["data"] == b"corrupt!"


def test_archive_tiering_requires_completion_and_never_accepts_quarantine():
    store, recovery, quarantine = stores()
    downloaded = source()
    proof = store.preserve(downloaded)

    with pytest.raises(RecoverySafetyError, match="not proven"):
        store.tier_archive(proof, completion_allowed=lambda: False)
    assert recovery.tier_calls == []

    store.tier_archive(proof, completion_allowed=lambda: True)
    assert recovery.blobs[proof.blob]["tier"] == "Archive"
    downloads_after_tier = len(recovery.downloaders)
    store.tier_archive(proof, completion_allowed=lambda: True)
    assert len(recovery.downloaders) == downloads_after_tier

    quarantine_proof = store.quarantine(downloaded)
    assert quarantine_proof.purpose == "quarantine"
    assert quarantine.blobs[quarantine_proof.blob]["data"] == (
        b"full-fidelity-source"
    )
    with pytest.raises(RecoverySafetyError, match="quarantine"):
        store.tier_archive(
            quarantine_proof, completion_allowed=lambda: True
        )
    # No method exists that can age-delete a retained recovery/quarantine copy.
    assert not hasattr(store, "delete_recovery")
    assert not hasattr(store, "delete_quarantine")


def test_archive_tier_proof_still_authorizes_generation_fenced_landing_delete():
    store, recovery, _ = stores()
    landing = FakeContainer("landing")
    downloaded = source()
    proof = store.preserve(downloaded)
    store.tier_archive(proof, completion_allowed=lambda: True)
    downloads_after_tier = len(recovery.downloaders)

    result = store.delete_landing(
        landing,
        downloaded.ref,
        source_sha256=downloaded.sha256,
        source_size_bytes=downloaded.size_bytes,
        recovery_proof=proof,
        completion_allowed=lambda: True,
    )

    assert result.deleted
    assert len(recovery.downloaders) == downloads_after_tier


def test_landing_delete_requires_matching_reverified_proof_and_completion():
    store, recovery, _ = stores()
    landing = FakeContainer("landing")
    downloaded = source()
    proof = store.preserve(downloaded)

    with pytest.raises(RecoverySafetyError, match="not proven"):
        store.delete_landing(
            landing,
            downloaded.ref,
            source_sha256=downloaded.sha256,
            source_size_bytes=downloaded.size_bytes,
            recovery_proof=proof,
            completion_allowed=lambda: False,
        )
    assert landing.delete_calls == []

    # A recovery object changed after proof is caught before landing deletion.
    recovery.blobs[proof.blob]["data"] = b"tampered"
    with pytest.raises(RecoveryConflict):
        store.delete_landing(
            landing,
            downloaded.ref,
            source_sha256=downloaded.sha256,
            source_size_bytes=downloaded.size_bytes,
            recovery_proof=proof,
            completion_allowed=lambda: True,
        )
    assert landing.delete_calls == []

    recovery.blobs[proof.blob]["data"] = b"full-fidelity-source"
    result = store.delete_landing(
        landing,
        downloaded.ref,
        source_sha256=downloaded.sha256,
        source_size_bytes=downloaded.size_bytes,
        recovery_proof=proof,
        completion_allowed=lambda: True,
    )
    assert result.deleted
    name, kwargs = landing.delete_calls[-1]
    assert name == downloaded.ref.name
    assert kwargs["etag"] == downloaded.ref.etag
    assert kwargs["version_id"] == downloaded.ref.version_id
    assert "match_condition" in kwargs


@pytest.mark.parametrize(
    "status,field",
    [(404, "already_absent"), (412, "generation_changed")],
)
def test_landing_delete_is_idempotent_and_never_deletes_a_replacement(status, field):
    store, _, _ = stores()
    landing = FakeContainer("landing")
    landing.delete_status = status
    downloaded = source()
    proof = store.preserve(downloaded)

    result = store.delete_landing(
        landing,
        downloaded.ref,
        source_sha256=downloaded.sha256,
        source_size_bytes=downloaded.size_bytes,
        recovery_proof=proof,
        completion_allowed=lambda: True,
    )

    assert not result.deleted
    assert getattr(result, field)
