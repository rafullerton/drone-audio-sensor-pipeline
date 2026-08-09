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
    delete_hold_blob_name,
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
        if name in self.blobs and not overwrite:
            raise FakeAzureError(409)
        payload = data.read()
        self._etag += 1
        self.blobs[name] = {
            "data": payload,
            "etag": f'"etag-{self._etag}"',
            "metadata": dict(metadata),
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


def stores_with_delete_hold():
    recovery = FakeContainer("raw-recovery")
    quarantine = FakeContainer("raw-quarantine")
    delete_hold = FakeContainer("raw-delete-hold")
    store = RecoveryStore(
        recovery,
        recovery_container_name="raw-recovery",
        quarantine_container=quarantine,
        quarantine_container_name="raw-quarantine",
        delete_hold_container=delete_hold,
        delete_hold_container_name="raw-delete-hold",
    )
    return store, recovery, quarantine, delete_hold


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


def test_delete_hold_is_generation_specific_immutable_and_fully_verified():
    store, _, _, delete_hold = stores_with_delete_hold()
    downloaded = source()
    downloaded.file.seek(5)

    proof = store.preserve_delete_hold(downloaded)

    staging_id = proof.blob.rsplit("/", 1)[1].removesuffix(".zip")
    assert proof.blob == delete_hold_blob_name(
        downloaded.ref, downloaded.sha256, staging_id=staging_id
    )
    assert proof.container == "raw-delete-hold"
    assert proof.sha256 == downloaded.sha256
    assert proof.bytes_verified == downloaded.size_bytes
    assert proof.purpose == "delete_hold"
    assert downloaded.file.tell() == 5
    assert delete_hold.blobs[proof.blob]["data"] == b"full-fidelity-source"
    assert delete_hold.upload_calls[0][1] is False
    metadata = delete_hold.blobs[proof.blob]["metadata"]
    assert metadata["retention"] == "lifecycle-managed-delete-hold"
    assert len(metadata["source_identity_sha256"]) == 64
    assert all(not item.readall_called for item in delete_hold.downloaders)

    # Every pre-delete retry creates a fresh base blob, so Last-Modified starts
    # a new lifecycle window without leaving an overwritten Blob version behind.
    delete_hold.blobs[proof.blob]["metadata"]["retention"] = "stale"
    retry = store.preserve_delete_hold(downloaded)
    assert retry.blob != proof.blob
    assert retry.etag != proof.etag
    assert retry.sha256 == proof.sha256
    assert retry.bytes_verified == proof.bytes_verified
    assert len(delete_hold.upload_calls) == 2
    assert len(delete_hold.downloaders) == 2
    assert len(delete_hold.blobs) == 2
    assert all(call[1] is False for call in delete_hold.upload_calls)
    assert delete_hold.blobs[retry.blob]["metadata"]["retention"] == (
        "lifecycle-managed-delete-hold"
    )


def test_delete_hold_path_does_not_alias_different_source_generations():
    store, _, _, delete_hold = stores_with_delete_hold()
    first = source(b"same bytes")
    second_ref = SourceRef(
        account=first.ref.account,
        container=first.ref.container,
        name=first.ref.name,
        etag='"new-landing-etag"',
        version_id="version-4",
    )
    second = DownloadedSource(
        ref=second_ref,
        sha256=first.sha256,
        size_bytes=first.size_bytes,
        file=io.BytesIO(b"same bytes"),
    )

    first_proof = store.preserve_delete_hold(first)
    second_proof = store.preserve_delete_hold(second)

    assert first_proof.blob != second_proof.blob
    assert first_proof.blob.split("/")[2] != second_proof.blob.split("/")[2]
    assert len(delete_hold.blobs) == 2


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
    assert "match_condition" in kwargs
    # versionId must NOT accompany the conditional: Azure answers that pairing
    # with 409 OperationNotAllowedOnRootBlob and no cleanup can proceed.
    assert "version_id" not in kwargs


def test_landing_delete_requires_and_reverifies_persisted_delete_hold_proof():
    store, recovery, _, delete_hold = stores_with_delete_hold()
    landing = FakeContainer("landing")
    downloaded = source()
    recovery_proof = store.preserve(downloaded)

    with pytest.raises(RecoverySafetyError, match="delete-hold proof is required"):
        store.delete_landing(
            landing,
            downloaded.ref,
            source_sha256=downloaded.sha256,
            source_size_bytes=downloaded.size_bytes,
            recovery_proof=recovery_proof,
            completion_allowed=lambda: True,
        )
    assert landing.delete_calls == []

    hold_proof = store.preserve_delete_hold(downloaded)
    downloads_before_delete = len(delete_hold.downloaders)
    recovery_downloads_before_delete = len(recovery.downloaders)

    def completion_after_copy_rereads():
        assert len(delete_hold.downloaders) == downloads_before_delete + 1
        assert len(recovery.downloaders) == recovery_downloads_before_delete + 1
        assert landing.delete_calls == []
        return True

    result = store.delete_landing(
        landing,
        downloaded.ref,
        source_sha256=downloaded.sha256,
        source_size_bytes=downloaded.size_bytes,
        recovery_proof=recovery_proof,
        delete_hold_proof=hold_proof,
        completion_allowed=completion_after_copy_rereads,
    )

    assert result.deleted
    assert result.delete_hold_proof == hold_proof
    # The persisted proof is fully re-read in the destructive call itself.
    assert len(delete_hold.downloaders) == downloads_before_delete + 1
    assert len(recovery.downloaders) >= 2
    name, kwargs = landing.delete_calls[-1]
    assert name == downloaded.ref.name
    assert kwargs["etag"] == downloaded.ref.etag
    assert "match_condition" in kwargs
    # versionId must NOT accompany the conditional: Azure answers that pairing
    # with 409 OperationNotAllowedOnRootBlob and no cleanup can proceed.
    assert "version_id" not in kwargs


def test_tampered_or_wrong_generation_delete_hold_proof_blocks_deletion():
    store, _, _, delete_hold = stores_with_delete_hold()
    landing = FakeContainer("landing")
    downloaded = source()
    recovery_proof = store.preserve(downloaded)
    hold_proof = store.preserve_delete_hold(downloaded)
    delete_hold.blobs[hold_proof.blob]["data"] = b"tampered"

    with pytest.raises(RecoveryConflict):
        store.delete_landing(
            landing,
            downloaded.ref,
            source_sha256=downloaded.sha256,
            source_size_bytes=downloaded.size_bytes,
            recovery_proof=recovery_proof,
            delete_hold_proof=hold_proof,
            completion_allowed=lambda: True,
        )
    assert landing.delete_calls == []

    delete_hold.blobs[hold_proof.blob]["data"] = b"full-fidelity-source"
    replacement = SourceRef(
        account=downloaded.ref.account,
        container=downloaded.ref.container,
        name=downloaded.ref.name,
        etag='"replacement-etag"',
        version_id="replacement-version",
    )
    with pytest.raises(RecoverySafetyError, match="does not match landing source"):
        store.delete_landing(
            landing,
            replacement,
            source_sha256=downloaded.sha256,
            source_size_bytes=downloaded.size_bytes,
            recovery_proof=recovery_proof,
            delete_hold_proof=hold_proof,
            completion_allowed=lambda: True,
        )
    assert landing.delete_calls == []


def test_delete_hold_proof_is_returned_on_idempotent_delete_retry():
    store, _, _, _ = stores_with_delete_hold()
    landing = FakeContainer("landing")
    landing.delete_status = 404
    downloaded = source()
    recovery_proof = store.preserve(downloaded)
    hold_proof = store.preserve_delete_hold(downloaded)

    result = store.delete_landing(
        landing,
        downloaded.ref,
        source_sha256=downloaded.sha256,
        source_size_bytes=downloaded.size_bytes,
        recovery_proof=recovery_proof,
        delete_hold_proof=hold_proof,
        completion_allowed=lambda: True,
    )

    assert not result.deleted
    assert result.already_absent
    assert result.delete_hold_proof == hold_proof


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


def test_conditional_delete_never_pairs_etag_with_version_id():
    """Regression: 409 OperationNotAllowedOnRootBlob.

    Sending If-Match together with versionId is rejected by Azure on the current
    generation, which blocked landing cleanup entirely. The ETag owns generation
    identity (models.generation), so it wins and versionId is omitted; fencing
    still holds because a replacement yields 412 -> generation_changed.
    """
    store, _recovery, _ = stores()
    landing = FakeContainer("landing")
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
    assert result.deleted
    _name, kwargs = landing.delete_calls[-1]
    assert kwargs["etag"] == downloaded.ref.etag
    assert "match_condition" in kwargs
    assert "version_id" not in kwargs, (
        "If-Match + versionId is the 409 OperationNotAllowedOnRootBlob pairing"
    )


def test_version_id_is_used_when_no_etag_is_available():
    """The fallback addressing mode still fences on one exact generation."""
    store, _recovery, _ = stores()
    landing = FakeContainer("landing")
    downloaded = source()
    proof = store.preserve(downloaded)
    object.__setattr__(downloaded.ref, "etag", "")
    result = store.delete_landing(
        landing,
        downloaded.ref,
        source_sha256=downloaded.sha256,
        source_size_bytes=downloaded.size_bytes,
        recovery_proof=proof,
        completion_allowed=lambda: True,
    )
    assert result.deleted
    _name, kwargs = landing.delete_calls[-1]
    assert kwargs["version_id"] == downloaded.ref.version_id
    assert "etag" not in kwargs and "match_condition" not in kwargs
