"""The ``users`` store — credential vault + authorization map in one container.

Two backends, same interface, mirroring the detections repo:
  * **Cosmos** (prod) — the ``users`` container, partition key ``/id`` (= email).
    The admin's managed identity already holds account-scoped Cosmos Data
    Contributor, so no new role grant is needed.
  * **File** (local dev / no Cosmos) — a JSON file, so the seed CLI and login
    work end to end without Azure.

The store is authoritative on every request (role/sites are re-read, never
cached in the cookie), so disable/changes take effect immediately.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

from .models import User

log = logging.getLogger("admin.auth.store")


class CosmosUsersStore:
    backend = "cosmos"

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    async def connect(self) -> None:
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.users_container)
        log.info("users store: cosmos %s/%s", self._cfg.cosmos_database, self._cfg.users_container)

    async def get(self, email: str) -> User | None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        eid = email.lower()
        try:
            doc = await self._container.read_item(item=eid, partition_key=eid)
            return User.from_doc(doc)
        except CosmosResourceNotFoundError:
            return None

    async def upsert(self, user: User) -> None:
        await self._container.upsert_item(user.to_doc())

    async def delete(self, email: str) -> None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        eid = email.lower()
        try:
            await self._container.delete_item(item=eid, partition_key=eid)
        except CosmosResourceNotFoundError:
            pass

    async def list(self) -> list[User]:
        out: list[User] = []
        async for d in self._container.query_items(query="SELECT * FROM c"):
            out.append(User.from_doc(d))
        return sorted(out, key=lambda u: u.email)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()
        self._client = self._container = self._credential = None


class FileUsersStore:
    """Local-dev backend: a JSON file keyed by email. Process-wide lock keeps
    concurrent upserts consistent within a single replica (dev only)."""

    backend = "file"

    def __init__(self, cfg) -> None:
        self._path = Path(cfg.users_file)
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not self._path.exists():
            self._path.write_text("{}")
        log.info("users store: file %s", self._path)

    def _load(self) -> dict:
        try:
            return json.loads(self._path.read_text() or "{}")
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, self._path)

    async def get(self, email: str) -> User | None:
        d = self._load().get(email.lower())
        return User.from_doc(d) if d else None

    async def upsert(self, user: User) -> None:
        async with self._lock:
            data = self._load()
            data[user.email.lower()] = user.to_doc()
            self._save(data)

    async def delete(self, email: str) -> None:
        async with self._lock:
            data = self._load()
            data.pop(email.lower(), None)
            self._save(data)

    async def list(self) -> list[User]:
        return sorted((User.from_doc(d) for d in self._load().values()), key=lambda u: u.email)

    async def close(self) -> None:
        return None


def build_users_store(cfg):
    if cfg.cosmos_endpoint:
        return CosmosUsersStore(cfg)
    return FileUsersStore(cfg)
