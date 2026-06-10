"""Authentication + site-RBAC for the admin dashboard.

Two login paths feed one identity:
  * **Entra** — Container Apps Easy Auth sets ``X-MS-CLIENT-PRINCIPAL-NAME``.
  * **Local** — username/password against the ``users`` store, for operators in
    a SCIF where Entra MFA isn't usable. A signed session cookie carries them.

Either path resolves to an email, then ONE lookup in the ``users`` store yields
the caller's role + allowed sites. The store is both the credential vault (local
users have a password hash; Entra users don't) and the authorization map. Every
site-bearing view is filtered to the caller's ``allowed_sites`` (``["*"]`` = all).
Default-deny: no ``users`` record -> no access.
"""

from .models import Principal, User
from .principal import Authenticator

__all__ = ["Principal", "User", "Authenticator"]
