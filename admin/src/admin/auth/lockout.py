"""Login throttle + lockout, backed by Redis (the admin already connects to it).

Single-factor passwords need brute-force protection. We count failures per email
AND per source IP in a sliding window; either crossing the threshold locks new
attempts for a cooldown. Best-effort: if Redis is unavailable we log and allow
(availability over a hard fail), since the SCIF network restriction is the
primary perimeter control.
"""

from __future__ import annotations

import logging

log = logging.getLogger("admin.auth.lockout")


class Lockout:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._r = None

    async def connect(self) -> None:
        import redis.asyncio as aioredis

        r = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
        await r.ping()  # raises if unreachable; only then do we keep the handle
        self._r = r

    def _keys(self, email: str, ip: str) -> list[str]:
        return [f"admin:lockout:email:{email.lower()}", f"admin:lockout:ip:{ip}"]

    async def is_locked(self, email: str, ip: str) -> bool:
        if self._r is None:
            return False
        try:
            for k in self._keys(email, ip):
                n = await self._r.get(k)
                if n is not None and int(n) >= self._cfg.login_max_failures:
                    return True
        except Exception as e:  # pragma: no cover
            log.warning("lockout check failed (allowing): %s", e)
        return False

    async def record_failure(self, email: str, ip: str) -> None:
        if self._r is None:
            return
        try:
            for k in self._keys(email, ip):
                n = await self._r.incr(k)
                if n == 1:
                    await self._r.expire(k, self._cfg.login_window_seconds)
                # On reaching the threshold, extend to the (longer) lock cooldown.
                if n == self._cfg.login_max_failures:
                    await self._r.expire(k, self._cfg.login_lock_seconds)
        except Exception as e:  # pragma: no cover
            log.warning("lockout record failed: %s", e)

    async def clear(self, email: str, ip: str) -> None:
        if self._r is None:
            return
        try:
            await self._r.delete(*self._keys(email, ip))
        except Exception:  # pragma: no cover
            pass

    async def close(self) -> None:
        if self._r is not None:
            await self._r.aclose()
            self._r = None
