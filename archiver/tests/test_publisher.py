from __future__ import annotations

import time

import numpy as np
import pytest
import soundfile as sf
from io import BytesIO

from archiver.blobstore import HourCommit
from archiver.catalog import AudioCatalog, CatalogCommitError
from archiver.config import Config
from archiver.packager import Burst, HourBucket
from archiver.publisher import ArchivePublicationError, ArchivePublisher


def _flac(samples):
    buf = BytesIO()
    sf.write(buf, np.asarray(samples, dtype=np.int16), 16_000, format="FLAC")
    return buf.getvalue()


def _bucket():
    bucket = HourBucket(
        device_id="DEV-1",
        origin="gov",
        hour_key="2026/08/08/20",
        opened_monotonic=time.monotonic(),
        sample_rate=16_000,
        site="Jordan",
    )
    bucket.add(Burst(
        device_id="DEV-1",
        origin="gov",
        seq=7,
        captured_ms=1_786_216_000_000,
        sample_rate=16_000,
        site="Jordan",
        flac=_flac([1, 2, 3, 4]),
    ))
    return bucket


class FakeBlob:
    def __init__(self):
        self.calls = []
        self.partition_claims = []
        self.partition_winner = None

    def upload_tier_for(self, _origin):
        raise AssertionError("catalog tier must come from the committed revision")

    def is_current_commit(self, **_kwargs):
        return True

    def claim_partition_layout(self, **kwargs):
        self.partition_claims.append(kwargs)
        return self.partition_winner or kwargs["window_seconds"]

    def commit_hour(self, **kwargs):
        manifest = kwargs["enrich"](dict(kwargs["manifest"]))
        manifest["_archive_commit"] = {
            "schema_version": 2,
            "transaction_id": "tx-1",
            "audio_sha256": "a" * 64,
        }
        commit = HourCommit(
            flac=kwargs["flac"],
            manifest=manifest,
            blob_path="audio/prod/DEV-1/2026/08/08/20.revisions/aa.flac",
            catalog_id_path="audio/prod/DEV-1/2026/08/08/20.flac",
            blob_tier="Cool",
        )
        kwargs["on_committed"](commit)
        self.calls.append(kwargs)
        return commit


class FakeCatalog:
    def __init__(self, *, fail_upsert=False, fail_soh=False):
        self.fail_upsert = fail_upsert
        self.fail_soh = fail_soh
        self.upserts = []
        self.enrolled = []
        self.soh_windows = []
        self.records = [{
            "id": "DEV-1:1786216000000",
            "device_id": "DEV-1",
            "captured_ms": 1_786_216_000_000,
            "battery": 88,
        }]
        self.partition_keys = ()

    def partition_keys_for_hour(
        self, _device, _hour, *, origin, strict=False
    ):
        assert strict
        assert origin == "gov"
        return self.partition_keys

    def read_soh_window(self, device, first, last, *, strict=False):
        if self.fail_soh:
            raise CatalogCommitError("SOH unavailable")
        assert strict
        self.soh_windows.append((device, first, last))
        return self.records

    def upsert(self, manifest, **kwargs):
        if self.fail_upsert:
            raise CatalogCommitError("catalog unavailable")
        self.upserts.append((manifest, kwargs))
        assert kwargs["strict"]
        assert kwargs["is_current"]()
        return True

    def enroll_token_device(self, *args):
        self.enrolled.append(args)


def _cfg():
    cfg = Config()
    cfg.catalog.endpoint = "https://cosmos.example"
    cfg.catalog.enabled = True
    cfg.catalog.soh_embed_enabled = True
    return cfg


def test_partition_lookup_uses_device_partitioned_authoritative_catalog():
    class PartitionContainer:
        def query_items(self, *, query, parameters, partition_key):
            assert "c.origin=@origin" in query
            assert "STARTSWITH(c.hour, @quarter_prefix)" in query
            assert parameters == [
                {"name": "@origin", "value": "gov"},
                {"name": "@hour", "value": "2026/08/07/10"},
                {"name": "@quarter_prefix", "value": "2026/08/07/10-"},
            ]
            assert partition_key == "EJ0B8"
            return ["2026/08/07/10-1500", "2026/08/07/10-0000"]

    catalog = AudioCatalog(_cfg())
    catalog._active = True
    catalog._container = PartitionContainer()

    assert catalog.partition_keys_for_hour(
        "EJ0B8", "2026/08/07/10", origin="gov", strict=True
    ) == ("2026/08/07/10-0000", "2026/08/07/10-1500")


def test_one_boundary_preserves_manifest_schema_and_embeds_exact_soh():
    blob = FakeBlob()
    catalog = FakeCatalog()
    commit = ArchivePublisher(
        _cfg(), blob, catalog, require_catalog=True, require_soh=True
    ).publish_hour(_bucket())

    # Source provenance belongs in the operational ledger, never this schema.
    assert set(commit.manifest["bursts"][0]) == {
        "seq", "captured_ms", "samples", "flac_bytes"
    }
    assert commit.manifest["soh_records"] == catalog.records
    assert commit.manifest["sensor_info"]["latest"] == catalog.records[0]
    assert catalog.upserts[0][1]["catalog_id_path"].endswith(
        "/DEV-1/2026/08/08/20.flac"
    )
    assert catalog.upserts[0][1]["flac_tier"] == "Cool"
    assert catalog.enrolled == [("DEV-1", "gov", "Jordan")]
    assert blob.partition_claims == [{
        "origin": "gov",
        "device_id": "DEV-1",
        "clock_hour_key": "2026/08/08/20",
        "window_seconds": 3600,
    }]


def test_catalog_layout_conflict_claims_catalog_family_before_archive_mutation():
    blob = FakeBlob()
    catalog = FakeCatalog()
    catalog.partition_keys = ("2026/08/08/20-1500",)
    publisher = ArchivePublisher(
        _cfg(), blob, catalog, require_catalog=True, require_soh=True
    )

    with pytest.raises(ArchivePublicationError, match="immutable winner"):
        publisher.publish_hour(_bucket())

    assert blob.partition_claims == [{
        "origin": "gov",
        "device_id": "DEV-1",
        "clock_hour_key": "2026/08/08/20",
        "window_seconds": 900,
    }]
    assert blob.calls == []


def test_empty_hour_adapts_to_existing_partition_marker_winner():
    blob = FakeBlob()
    blob.partition_winner = 3600
    publisher = ArchivePublisher(
        _cfg(), blob, FakeCatalog(), require_catalog=True, require_soh=True
    )

    assert publisher.resolve_partition_window(
        origin="gov",
        device_id="DEV-1",
        clock_hour_key="2026/08/08/20",
        proposed_window=900,
    ) == 3600


def test_soh_query_uses_full_source_bounds_without_changing_audio_manifest():
    bucket = _bucket()
    retained_ms = bucket.bursts[0].captured_ms
    bucket.soh_window_first_captured_ms = retained_ms - 5_000
    bucket.soh_window_last_captured_ms = retained_ms + 5_000
    catalog = FakeCatalog()

    commit = ArchivePublisher(
        _cfg(), FakeBlob(), catalog, require_catalog=True, require_soh=True
    ).publish_hour(bucket)

    assert catalog.soh_windows == [(
        "DEV-1", retained_ms - 5_000, retained_ms + 5_000
    )]
    assert commit.manifest["first_captured_ms"] == retained_ms
    assert commit.manifest["last_captured_ms"] == retained_ms


def test_required_catalog_failure_propagates_before_adapter_cleanup():
    publisher = ArchivePublisher(
        _cfg(), FakeBlob(), FakeCatalog(fail_upsert=True),
        require_catalog=True, require_soh=True,
    )
    with pytest.raises(CatalogCommitError, match="catalog unavailable"):
        publisher.publish_hour(_bucket())


def test_required_soh_failure_blocks_publication():
    blob = FakeBlob()
    publisher = ArchivePublisher(
        _cfg(), blob, FakeCatalog(fail_soh=True),
        require_catalog=True, require_soh=True,
    )
    with pytest.raises(CatalogCommitError, match="SOH unavailable"):
        publisher.publish_hour(_bucket())
    assert not blob.calls


def test_empty_policy_omitted_hour_is_not_given_a_new_manifest_dialect():
    bucket = _bucket()
    bucket.bursts.clear()
    publisher = ArchivePublisher(
        _cfg(), FakeBlob(), FakeCatalog(),
        require_catalog=True, require_soh=True,
    )
    with pytest.raises(RuntimeError, match="empty canonical hour"):
        publisher.publish_hour(bucket)
