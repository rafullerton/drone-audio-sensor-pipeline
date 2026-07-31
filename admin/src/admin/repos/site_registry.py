"""Admin-created site/org registry (Redis `sites:registry` + `sites:registry:orgs`).

Sites and orgs the operator adds from the Pending Phones page live here, so a new
site can route end-to-end WITHOUT a code change. The SAME Redis hash is read by
ingest and validator at startup (they call ``site.load_site_registry``), so a site
created here also reaches the detection-stamping path — RBAC stays consistent
across services (a detection is stamped with the same site+org the admin filters
on). HARDCODED sites always win: ``load_site_registry`` ignores a registry entry
that collides with a built-in, and ``create_site`` refuses one up front.

Storage
  sites:registry       HASH  site_name -> JSON {codeword, org, by, ts}
  sites:registry:orgs  SET   org names created by super-admins ahead of any site

Best-effort reads: if Redis is down the app still runs on the hardcoded baseline
(``reload`` logs and leaves the in-process maps at their built-in defaults). Writes
raise so the operator sees the failure instead of a silent no-op.
"""

from __future__ import annotations

import json
import logging
import time

from .. import site as site_mod

log = logging.getLogger("admin.site_registry")

REGISTRY_HASH = "sites:registry"
REGISTRY_ORGS_SET = "sites:registry:orgs"


class SiteRegistryRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._r = None

    @property
    def configured(self) -> bool:
        return self._r is not None

    async def connect(self) -> None:
        import redis.asyncio as aioredis

        self._r = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
        await self._r.ping()
        await self.reload()

    async def _read(self) -> tuple[dict, list[str]]:
        """(sites, orgs) straight from Redis. sites={name:{codeword,org,by,ts}}."""
        sites: dict = {}
        orgs: list[str] = []
        if self._r is None:
            return sites, orgs
        raw = await self._r.hgetall(REGISTRY_HASH)
        for name, blob in (raw or {}).items():
            try:
                sites[name] = json.loads(blob)
            except Exception:  # noqa: BLE001 — skip one corrupt row, keep the rest
                log.warning("site_registry: bad JSON for site %r", name)
        try:
            members = await self._r.smembers(REGISTRY_ORGS_SET)
            orgs = sorted(members or [])
        except Exception as e:  # noqa: BLE001
            log.warning("site_registry orgs read failed: %s", e)
        return sites, orgs

    async def reload(self) -> None:
        """Merge the Redis registry into the in-process site maps (hardcoded wins).
        Called on connect and after every write; never raises (falls back to the
        hardcoded baseline so a Redis blip can't take the admin down)."""
        try:
            sites, orgs = await self._read()
            site_mod.load_site_registry(sites, orgs)
            log.info("site_registry loaded (%d admin sites, %d extra orgs)",
                     len(sites), len(orgs))
        except Exception as e:  # noqa: BLE001
            log.warning("site_registry reload failed (%s); using hardcoded baseline", e)

    async def sites(self) -> dict:
        """The admin-created sites (name -> record), for display/audit."""
        s, _ = await self._read()
        return s

    async def create_site(self, name: str, codeword: str, org: str, by: str) -> dict:
        """Register a new site, then hot-reload the in-process maps. Returns the
        stored record. Raises ValueError on bad input / a hardcoded or codeword
        collision (surfaced to the operator, not silently dropped)."""
        name = (name or "").strip()
        codeword = (codeword or "").strip().upper().replace(" ", "")
        org = (org or "").strip()
        if not name:
            raise ValueError("site name is required")
        if not codeword:
            raise ValueError("codeword is required")
        if not org:
            raise ValueError("org is required")
        # A built-in site can't be redefined — load_site_registry would ignore the
        # entry, so refuse rather than let the operator think it took.
        if name in site_mod._HARDCODED_CODEWORDS or name in site_mod._HARDCODED_SITE_ORG:
            raise ValueError(f"{name!r} is a built-in site and cannot be redefined")
        # Codeword must be unambiguous — normalize_site maps a device id by codeword,
        # so two sites sharing one codeword would cross-route.
        for other, cw in site_mod.SITE_CODEWORDS.items():
            if cw.upper() == codeword and other != name:
                raise ValueError(f"codeword {codeword!r} already used by site {other!r}")
        if self._r is None:
            raise RuntimeError("registry storage unavailable")
        rec = {"codeword": codeword, "org": org, "by": by or "?", "ts": int(time.time())}
        await self._r.hset(REGISTRY_HASH, name, json.dumps(rec))
        await self.reload()
        log.info("site_registry: %s created site %r (%s / %s)", by, name, codeword, org)
        return {"name": name, **rec}

    async def create_org(self, org: str, by: str) -> str:
        """Register a new org (super-admins), then hot-reload. Returns the org name."""
        org = (org or "").strip()
        if not org:
            raise ValueError("org name is required")
        if org in (site_mod.AZURE_ORG, site_mod.ALL_ORGS):
            raise ValueError(f"{org!r} is reserved")
        if self._r is None:
            raise RuntimeError("registry storage unavailable")
        await self._r.sadd(REGISTRY_ORGS_SET, org)
        await self.reload()
        log.info("site_registry: %s created org %r", by, org)
        return org

    async def close(self) -> None:
        if self._r is not None:
            try:
                await self._r.aclose()
            except Exception:  # noqa: BLE001
                pass
            self._r = None
