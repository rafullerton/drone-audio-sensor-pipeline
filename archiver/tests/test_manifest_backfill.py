"""Manifest metadata backfills must never restore a stale audio pointer."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from azure.core import MatchConditions
from azure.core.exceptions import ResourceModifiedError


def _module():
    path = Path(__file__).parents[2] / "scripts" / "backfill_manifest_soh.py"
    spec = importlib.util.spec_from_file_location("backfill_manifest_soh_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _Downloader:
    def __init__(self, data, etag):
        self._data = data
        self.properties = SimpleNamespace(etag=etag)

    def readall(self):
        return self._data


class _Blob:
    def __init__(self):
        self.etag = '"v1"'
        self.data = json.dumps({"pointer": "revision-a"}).encode()
        self.kwargs = None

    def download_blob(self):
        return _Downloader(self.data, self.etag)

    def upload_blob(self, data, **kwargs):
        if kwargs.get("etag") != self.etag:
            raise ResourceModifiedError("stale manifest")
        self.data = bytes(data)
        self.kwargs = kwargs


def test_soh_backfill_uses_download_etag_as_if_match_fence():
    mod = _module()
    blob = _Blob()
    doc, etag = mod._download_manifest(blob)
    doc["soh_records"] = [{"captured_ms": 1}]

    mod._upload_manifest_if_current(
        blob, doc, etag=etag, standard_blob_tier="Cool",
        content_settings="json",
    )

    assert json.loads(blob.data)["pointer"] == "revision-a"
    assert blob.kwargs["etag"] == '"v1"'
    assert blob.kwargs["match_condition"] is MatchConditions.IfNotModified


def test_soh_backfill_rejects_manifest_changed_after_read():
    mod = _module()
    blob = _Blob()
    doc, etag = mod._download_manifest(blob)
    blob.etag = '"v2"'  # live archiver committed a newer audio revision

    with pytest.raises(ResourceModifiedError):
        mod._upload_manifest_if_current(
            blob, doc, etag=etag, standard_blob_tier="Cool",
            content_settings="json",
        )


def test_manifest_get_without_etag_fails_closed_without_separate_head():
    mod = _module()

    class NoEtagBlob:
        def download_blob(self):
            return _Downloader(b'{"pointer":"revision-a"}', None)

        def get_blob_properties(self):
            raise AssertionError("a later HEAD must never supply the GET's fence")

    with pytest.raises(RuntimeError, match="GET did not return an ETag"):
        mod._download_manifest(NoEtagBlob())
