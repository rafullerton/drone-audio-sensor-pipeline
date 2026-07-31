"""Auth data model: the stored User record and the request-time Principal."""

from __future__ import annotations

from dataclasses import dataclass, field

ROLE_ADMIN = "admin"
ROLE_VIEWER = "viewer"
ALL_SITES = "*"
ALL_ORGS = "*"


@dataclass
class User:
    """A row in the ``users`` store. One record per email.

    ``password_hash`` is set for LOCAL users and ``None`` for Entra-only users
    (who authenticate via Easy Auth; the record exists only to authorize them).
    """

    email: str
    role: str = ROLE_VIEWER
    allowed_sites: list[str] = field(default_factory=list)  # ["*"] = all sites
    # Org / branch tenancy (Phase-1). ["*"] = all orgs = no org restriction (the
    # default, so existing users are unaffected until an org is assigned). Scopes
    # what the operator sees once filter_by_org is wired into the views.
    allowed_orgs: list[str] = field(default_factory=lambda: [ALL_ORGS])
    password_hash: str | None = None
    disabled: bool = False
    must_change_pw: bool = False
    created_ms: int = 0
    created_by: str = ""
    updated_ms: int = 0
    updated_by: str = ""
    last_login_ms: int = 0

    @property
    def is_local(self) -> bool:
        return bool(self.password_hash)

    def to_doc(self) -> dict:
        d = {
            "id": self.email.lower(),
            "email": self.email.lower(),
            "role": self.role,
            "allowed_sites": self.allowed_sites,
            "allowed_orgs": self.allowed_orgs,
            "password_hash": self.password_hash,
            "disabled": self.disabled,
            "must_change_pw": self.must_change_pw,
            "created_ms": self.created_ms,
            "created_by": self.created_by,
            "updated_ms": self.updated_ms,
            "updated_by": self.updated_by,
            "last_login_ms": self.last_login_ms,
        }
        return d

    @classmethod
    def from_doc(cls, d: dict) -> "User":
        return cls(
            email=(d.get("email") or d.get("id") or "").lower(),
            role=d.get("role", ROLE_VIEWER),
            allowed_sites=list(d.get("allowed_sites") or []),
            allowed_orgs=list(d.get("allowed_orgs") or [ALL_ORGS]),
            password_hash=d.get("password_hash"),
            disabled=bool(d.get("disabled", False)),
            must_change_pw=bool(d.get("must_change_pw", False)),
            created_ms=int(d.get("created_ms") or 0),
            created_by=d.get("created_by", ""),
            updated_ms=int(d.get("updated_ms") or 0),
            updated_by=d.get("updated_by", ""),
            last_login_ms=int(d.get("last_login_ms") or 0),
        )


@dataclass
class Principal:
    """The authenticated caller for one request."""

    email: str
    role: str
    allowed_sites: list[str]
    source: str  # "entra" | "local" | "anonymous"
    must_change_pw: bool = False
    allowed_orgs: list[str] = field(default_factory=lambda: [ALL_ORGS])  # ["*"] = all orgs

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def sees_all(self) -> bool:
        return ALL_SITES in self.allowed_sites

    def can_see(self, site: str | None) -> bool:
        return self.sees_all or (site in self.allowed_sites)

    @property
    def sites_label(self) -> str:
        return "all sites" if self.sees_all else (", ".join(self.allowed_sites) or "none")

    @property
    def sees_all_orgs(self) -> bool:
        return ALL_ORGS in self.allowed_orgs

    def can_see_org(self, org: str | None) -> bool:
        return self.sees_all_orgs or (org in self.allowed_orgs)

    @property
    def orgs_label(self) -> str:
        return "all orgs" if self.sees_all_orgs else (", ".join(self.allowed_orgs) or "none")
