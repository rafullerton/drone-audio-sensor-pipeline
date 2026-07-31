"""Unified identity + authorization resolver.

Resolves ONE :class:`Principal` per request from whichever path authenticated the
caller:
  * Entra (Easy Auth header) -> email, source="entra"
  * local session cookie     -> email, source="local"
  * neither, and auth not required (dev) -> anonymous admin-all

The email is then looked up in the users store for role + allowed_sites
(default-deny: unknown or disabled -> no access). For an Entra-authenticated
caller with no users record, that's a 403 (authenticated but not provisioned),
distinct from an anonymous caller who just needs to log in (401/redirect).
"""

from __future__ import annotations

import logging
import time

from fastapi import Request

from .audit import AuditLog
from .lockout import Lockout
from .models import ALL_ORGS, ALL_SITES, ROLE_ADMIN, Principal, User
from .passwords import needs_rehash, verify_password
from .sessions import COOKIE_NAME, SessionCodec
from .store import build_users_store

log = logging.getLogger("admin.auth")

ENTRA_HEADER = "X-MS-CLIENT-PRINCIPAL-NAME"


def client_ip(request: Request) -> str:
    # Container Apps puts the real client in X-Forwarded-For (left-most hop).
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "-"


class Authenticator:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._store = build_users_store(cfg)
        self._sessions = SessionCodec(cfg.session_secret, cfg.session_max_age_seconds)
        self._lockout = Lockout(cfg)
        self._audit = AuditLog(cfg)

    @property
    def store(self):
        return self._store

    @property
    def audit(self) -> AuditLog:
        return self._audit

    async def connect(self) -> None:
        await self._store.connect()
        try:
            await self._lockout.connect()
        except Exception as e:
            log.warning("lockout backend unavailable (login throttle off): %s", e)
        await self._audit.connect()

    async def close(self) -> None:
        await self._audit.close()
        await self._lockout.close()
        await self._store.close()

    # ---- request-time resolution ------------------------------------------
    async def resolve(self, request: Request) -> Principal | None:
        """Authorized Principal, or None. On None, ``request.state.auth_email``
        is set iff the caller WAS authenticated but isn't provisioned/enabled
        (so the caller-facing layer can 403 vs redirect-to-login)."""
        request.state.auth_email = None

        email, source = self._identify(request)
        if not email:
            if not self._cfg.require_auth:
                return Principal("anonymous", ROLE_ADMIN, [ALL_SITES], "anonymous")
            return None

        user = await self._store.get(email)
        if user is None or user.disabled:
            request.state.auth_email = email  # authenticated but not authorized
            return None
        return Principal(
            email=user.email,
            role=user.role,
            allowed_sites=user.allowed_sites or [],
            source=source,
            must_change_pw=user.must_change_pw,
            allowed_orgs=user.allowed_orgs or [ALL_ORGS],
        )

    def _identify(self, request: Request) -> tuple[str | None, str]:
        hdr = request.headers.get(ENTRA_HEADER)
        if hdr:
            return hdr.lower(), "entra"
        data = self._sessions.read(request.cookies.get(COOKIE_NAME))
        if data and data.get("email"):
            return str(data["email"]).lower(), "local"
        return None, ""

    # ---- local login ------------------------------------------------------
    async def login(self, email: str, password: str, ip: str) -> tuple[Principal | None, str]:
        """Verify local credentials. Returns (principal, reason). principal is
        None on any failure; reason is a safe message for the login page."""
        email = (email or "").lower().strip()
        if await self._lockout.is_locked(email, ip):
            await self._audit.record(actor=email, action="login", ok=False, ip=ip,
                                     detail="locked out")
            return None, "Too many failed attempts. Try again later."

        user = await self._store.get(email)
        # Constant-ish path: always run a verify to blunt user-enumeration timing.
        ok = bool(user) and not user.disabled and user.is_local and \
            verify_password(user.password_hash, password)
        if not ok:
            await self._lockout.record_failure(email, ip)
            await self._audit.record(actor=email, action="login", ok=False, ip=ip,
                                     detail="bad credentials" if user else "no such user")
            return None, "Invalid email or password."

        await self._lockout.clear(email, ip)
        # Opportunistic rehash if params changed.
        if needs_rehash(user.password_hash or ""):
            from .passwords import hash_password
            user.password_hash = hash_password(password)
        user.last_login_ms = int(time.time() * 1000)
        await self._store.upsert(user)
        await self._audit.record(actor=email, action="login", ok=True, ip=ip, detail="local")
        return Principal(user.email, user.role, user.allowed_sites or [], "local",
                         user.must_change_pw, user.allowed_orgs or [ALL_ORGS]), ""

    def issue_cookie(self, email: str) -> str:
        return self._sessions.issue(email, "local")

    async def set_password(self, email: str, new_password: str, actor: str, ip: str = "") -> None:
        from .passwords import hash_password

        user = await self._store.get(email)
        if user is None:
            raise ValueError("no such user")
        user.password_hash = hash_password(new_password)
        user.must_change_pw = False
        user.updated_ms = int(time.time() * 1000)
        user.updated_by = actor
        await self._store.upsert(user)
        await self._audit.record(actor=actor, action="password_set", target=email, ip=ip)

    # ---- user administration ---------------------------------------------
    async def upsert_user(self, user: User, actor: str, ip: str = "") -> None:
        existing = await self._store.get(user.email)
        now = int(time.time() * 1000)
        if existing is None:
            user.created_ms, user.created_by = now, actor
        else:
            # Preserve credential + provenance unless explicitly changed.
            user.created_ms = existing.created_ms or now
            user.created_by = existing.created_by or actor
            if user.password_hash is None:
                user.password_hash = existing.password_hash
            user.last_login_ms = existing.last_login_ms
        user.updated_ms, user.updated_by = now, actor
        await self._store.upsert(user)
        await self._audit.record(actor=actor, action="user_upsert", target=user.email, ip=ip,
                                 detail=f"role={user.role} sites={','.join(user.allowed_sites) or '-'} disabled={user.disabled}")

    async def delete_user(self, email: str, actor: str, ip: str = "") -> None:
        await self._store.delete(email)
        await self._audit.record(actor=actor, action="user_delete", target=email, ip=ip)
