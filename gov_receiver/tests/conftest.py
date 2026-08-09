"""Import the receiver without Azure credentials, Redis, or geocoder data."""
from __future__ import annotations

import os
import sys
import types
from pathlib import Path


os.environ.setdefault("RECV_REDIS_URL", "redis://localhost:6379/15")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ROOT))


class ResourceNotFoundError(Exception):
    pass


class ResourceModifiedError(Exception):
    pass


azure = types.ModuleType("azure")
azure.__path__ = []
core = types.ModuleType("azure.core")
core.__path__ = []
core.MatchConditions = types.SimpleNamespace(IfNotModified="IfNotModified")
exceptions = types.ModuleType("azure.core.exceptions")
exceptions.ResourceNotFoundError = ResourceNotFoundError
exceptions.ResourceModifiedError = ResourceModifiedError
storage = types.ModuleType("azure.storage")
storage.__path__ = []
blob = types.ModuleType("azure.storage.blob")


class ContainerClient:
    pass


class BlobPrefix:
    pass


blob.ContainerClient = ContainerClient
blob.BlobPrefix = BlobPrefix
sys.modules.update({
    "azure": azure,
    "azure.core": core,
    "azure.core.exceptions": exceptions,
    "azure.storage": storage,
    "azure.storage.blob": blob,
})

geo_site = types.ModuleType("geo_site")
geo_site.locate = lambda lat, lon: {"site": "Test Site", "us": True}
sys.modules["geo_site"] = geo_site
