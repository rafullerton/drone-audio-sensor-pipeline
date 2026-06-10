"""Signed, time-limited session cookie for local logins.

A tamper-proof cookie (itsdangerous, HMAC over the app's session secret) carries
only the email + source. The authoritative role/sites are re-read from the users
store on every request, so disabling a user or narrowing their sites takes effect
immediately — the cookie is an identity assertion, never an authorization cache.
"""

from __future__ import annotations

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

COOKIE_NAME = "admin_session"


class SessionCodec:
    def __init__(self, secret: str, max_age_seconds: int) -> None:
        self._s = URLSafeTimedSerializer(secret, salt="admin-session")
        self._max_age = max_age_seconds

    def issue(self, email: str, source: str = "local") -> str:
        return self._s.dumps({"email": email.lower(), "src": source})

    def read(self, token: str | None) -> dict | None:
        if not token:
            return None
        try:
            return self._s.loads(token, max_age=self._max_age)
        except (SignatureExpired, BadSignature, Exception):
            return None
