"""Bearer-token auth scaffold for review — present but NOT enforced by default.

Selected by ``REVIEW_AUTH_MODE``:
  - ``off`` (default) — no auth; every request allowed (today's behavior).
  - ``mock`` — require ``Authorization: Bearer <token>``, but DON'T verify the
    signature; decode the claims best-effort (logs ``sub``). Lets a client/token
    flow be exercised end-to-end before real validation is switched on.
  - ``keycloak`` — verify the JWT against the realm JWKS (signature + expiry +
    issuer [+ audience]). Real enforcement. Needs ``REVIEW_KC_URL`` +
    ``REVIEW_KC_REALM`` [+ ``REVIEW_KC_AUDIENCE``]. PyJWT is imported lazily so
    ``off``/``mock`` don't require it.

Deploying this changes nothing until ``REVIEW_AUTH_MODE`` is set to mock/keycloak
— so it ships disabled, ready to flip. (WebSocket auth is separate and not gated
here; the gate covers HTTP ``/api/*`` via the server middleware.)
"""

from __future__ import annotations

import base64
import json
import logging

log = logging.getLogger("review.auth")


class AuthError(Exception):
    """Raised to reject a request (server maps it to HTTP 401)."""


def _decode_unverified(token: str) -> dict:
    """Base64-decode a JWT payload WITHOUT verifying — mock mode only."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


class Authenticator:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._jwks = None  # lazily built PyJWKClient (keycloak mode)

    @property
    def mode(self) -> str:
        return (self._cfg.auth_mode or "off").lower()

    def _bearer(self, request) -> str | None:
        h = request.headers.get("Authorization", "")
        return h[7:].strip() if h[:7].lower() == "bearer " else None

    async def authenticate(self, request) -> dict | None:
        """Return claims (None when mode=off). Raise AuthError to reject."""
        mode = self.mode
        if mode == "off":
            return None
        token = self._bearer(request)
        if not token:
            raise AuthError("missing bearer token")
        if mode == "mock":
            claims = _decode_unverified(token)
            log.info("mock auth (UNVERIFIED): sub=%s aud=%s", claims.get("sub"), claims.get("aud"))
            return claims
        if mode == "keycloak":
            return self._verify_keycloak(token)
        raise AuthError(f"unknown auth mode '{mode}'")

    def _verify_keycloak(self, token: str) -> dict:
        try:
            import jwt
            from jwt import PyJWKClient
        except ImportError as e:  # pragma: no cover
            raise AuthError("keycloak mode needs PyJWT[crypto] installed") from e
        if not self._cfg.kc_url or not self._cfg.kc_realm:
            raise AuthError("keycloak mode needs REVIEW_KC_URL + REVIEW_KC_REALM")
        if self._jwks is None:
            certs = (f"{self._cfg.kc_url.rstrip('/')}/realms/"
                     f"{self._cfg.kc_realm}/protocol/openid-connect/certs")
            self._jwks = PyJWKClient(certs)
        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
            aud = self._cfg.kc_audience or None
            return jwt.decode(
                token, key, algorithms=["RS256"], audience=aud,
                options={"verify_aud": bool(aud)},
            )
        except Exception as e:
            raise AuthError(f"token rejected: {e}") from e
