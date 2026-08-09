from __future__ import annotations

import pytest

from archiver.catalog import AudioCatalog, CatalogCommitError
from archiver.config import Config
from archiver.publisher import ArchivePublisher


class BlobReads:
    def manifest_path_for(self, origin, device_id, hour_key):
        return f"audio/manifests/{origin}/{device_id}/{hour_key}.manifest.json"

    def read_hour(self, **kwargs):
        return b"flac", {"hour": kwargs["hour_key"]}

    def is_current_commit(self, **kwargs):
        return kwargs["transaction_id"] == "current"


class CatalogReads:
    def read_archive_entry(self, device_id, catalog_id_path, *, strict=False):
        assert strict is True
        return {"device_id": device_id, "catalog_id_path": catalog_id_path}

    def read_soh_history_record(self, device_id, record_id, *, strict=False):
        assert strict is True
        return {"device_id": device_id, "id": record_id}


def test_publisher_cleanup_reads_delegate_to_strict_storage_boundaries():
    publisher = ArchivePublisher(Config(), BlobReads(), CatalogReads())

    assert publisher.manifest_path_for_identity(
        origin="gov", device_id="DEV", hour_key="2026/08/08/20"
    ).endswith("gov/DEV/2026/08/08/20.manifest.json")
    assert publisher.read_current_hour(
        origin="gov", device_id="DEV", hour_key="2026/08/08/20"
    ) == (b"flac", {"hour": "2026/08/08/20"})
    assert publisher.is_current_commit(
        origin="gov",
        device_id="DEV",
        hour_key="2026/08/08/20",
        transaction_id="current",
    )
    assert publisher.read_catalog_entry("DEV", "audio/prod/DEV/hour.flac") == {
        "device_id": "DEV",
        "catalog_id_path": "audio/prod/DEV/hour.flac",
    }
    assert publisher.read_soh_history_record("DEV", "DEV:1") == {
        "device_id": "DEV",
        "id": "DEV:1",
    }


class ReadContainer:
    def __init__(self, value):
        self.value = value
        self.calls = []

    def read_item(self, *, item, partition_key):
        self.calls.append((item, partition_key))
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


def test_catalog_exact_reads_keep_etags_and_use_expected_partitions():
    catalog = AudioCatalog(Config())
    catalog._active = True
    catalog._container = ReadContainer({"id": "row", "_etag": "catalog-etag"})
    catalog._soh_history = ReadContainer({"id": "DEV:1", "_etag": "soh-etag"})

    row = catalog.read_archive_entry(
        "DEV", "audio/prod/DEV/hour.flac", strict=True
    )
    soh = catalog.read_soh_history_record("DEV", "DEV:1", strict=True)

    assert row["_etag"] == "catalog-etag"
    assert soh["_etag"] == "soh-etag"
    assert catalog._container.calls == [("audio_prod_DEV_hour.flac", "DEV")]
    assert catalog._soh_history.calls == [("DEV:1", "DEV")]


def test_catalog_exact_read_failure_is_strict():
    catalog = AudioCatalog(Config())
    catalog._active = True
    catalog._container = ReadContainer(RuntimeError("Cosmos unavailable"))

    with pytest.raises(CatalogCommitError, match="Cosmos unavailable"):
        catalog.read_archive_entry(
            "DEV", "audio/prod/DEV/hour.flac", strict=True
        )
