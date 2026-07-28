"""Central authorization policy — the one place that answers
'can THIS principal do THIS action (on a resource at THIS site)?'.

Today it encodes the EXISTING model explicitly so nothing changes in enforcement:
  * RBAC core  — role -> permitted actions (admin = everything, viewer = read).
  * ABAC attrs — ``allowed_sites`` scopes site-bearing resources (Principal.can_see);
                 the ``manage_users`` write additionally requires an Entra (SSO) source.

It is the seam for a richer RBAC (more roles / finer permissions) or ABAC
(attribute policies: region, classification, time-of-day, …) rollout: call sites
move onto ``authorize(...)`` incrementally, and the ``/authz/test`` page plus the
``/api/authz/*`` endpoints exercise this module live without changing behavior.
"""

from __future__ import annotations

from dataclasses import dataclass

from .auth.models import Principal, ROLE_ADMIN, ROLE_VIEWER

# Verbs the app gates on. Extend as real enforcement moves onto authorize().
ACTIONS: tuple[str, ...] = (
    "view",              # read a resource (site-scoped)
    "export",            # download / export data (site-scoped)
    "command",           # queue a device command (reboot / active / inactive / wipe)
    "locate",            # force a GPS fix
    "set_capture_mode",  # flip a phone Data / Edge / Both
    "ota",               # push an OTA descriptor
    "edit_config",       # change device / pipeline config
    "manage_users",      # create / modify users (also requires an Entra source)
)

# RBAC core: role -> allowed actions. Site scoping is applied separately (ABAC).
ROLE_PERMS: dict[str, set[str]] = {
    ROLE_VIEWER: {"view", "export"},
    ROLE_ADMIN: set(ACTIONS),
}

# ABAC layers.
SITE_SCOPED: set[str] = {            # subject to allowed_sites (Principal.can_see)
    "view", "export", "command", "locate", "set_capture_mode", "ota", "edit_config",
}
ENTRA_ONLY: set[str] = {"manage_users"}   # requires an Entra (SSO) sign-in, not a local pw


@dataclass(frozen=True)
class Decision:
    allow: bool
    reason: str

    def to_dict(self) -> dict:
        return {"allow": self.allow, "reason": self.reason}


def effective_permissions(p: Principal) -> list[str]:
    """Actions this principal's role grants, ignoring per-resource attributes."""
    return [a for a in ACTIONS if a in ROLE_PERMS.get(p.role, set())]


def authorize(p: Principal, action: str, *, site: str | None = None) -> Decision:
    """Single decision point: may ``p`` perform ``action`` (on a resource at ``site``)?

    Mirrors today's enforcement exactly, made explicit and testable:
      1. RBAC — the role must grant the action.
      2. ABAC (source) — ``manage_users`` requires an Entra sign-in.
      3. ABAC (site)  — a site-scoped resource must be in ``allowed_sites``.
    """
    if action not in ACTIONS:
        return Decision(False, f"unknown action '{action}'")
    if action not in ROLE_PERMS.get(p.role, set()):
        return Decision(False, f"role '{p.role}' does not grant '{action}'")
    if action in ENTRA_ONLY and p.source != "entra":
        return Decision(False, f"'{action}' requires an Entra (SSO) sign-in; source is '{p.source}'")
    if action in SITE_SCOPED and site is not None and not p.can_see(site):
        return Decision(False, f"site '{site}' not in allowed_sites ({p.sites_label})")
    scope = f" @ site '{site}'" if site else ""
    return Decision(True, f"role '{p.role}' grants '{action}'{scope}")
