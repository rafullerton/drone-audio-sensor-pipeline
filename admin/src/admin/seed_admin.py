"""Bootstrap / manage admin users from the command line.

The users store starts empty, so the first admin (and the SCIF break-glass
admins, who can't use Entra MFA) must be created out-of-band. Run this with the
admin's data env (ADMIN_COSMOS_* + Azure creds) — locally with `az login` as an
operator holding Cosmos Data Contributor, or inside the container.

  python -m admin.seed_admin --email ops1@example.us --role admin --sites '*'
  python -m admin.seed_admin --email viewer@example.us --role viewer --sites Shaw,Patrick

Password: pass --password, or omit to be prompted (not echoed). New local users
are flagged must_change_pw so the operator sets their own on first login. Pass
--no-force-change to skip (e.g. when you set the final password yourself).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
import time

from .auth.models import ALL_SITES, ROLE_ADMIN, ROLE_VIEWER, User
from .auth.passwords import hash_password, policy_error
from .auth.store import build_users_store
from .config import Config


def _parse_sites(raw: str) -> list[str]:
    raw = raw.strip()
    if raw in ("*", "all"):
        return [ALL_SITES]
    return [s.strip() for s in raw.split(",") if s.strip()]


async def _run(args) -> int:
    cfg = Config()
    store = build_users_store(cfg)
    await store.connect()
    try:
        if args.list:
            for u in await store.list():
                kind = "local" if u.is_local else "entra"
                flags = ",".join(f for f, on in (("disabled", u.disabled),
                                                 ("must_change_pw", u.must_change_pw)) if on)
                print(f"{u.email:32} {u.role:6} {kind:5} sites={','.join(u.allowed_sites) or '-'} {flags}")
            return 0

        email = (args.email or "").lower().strip()
        if not email:
            print("--email required", file=sys.stderr)
            return 2

        if args.delete:
            await store.delete(email)
            print(f"deleted {email}")
            return 0

        existing = await store.get(email)
        role = args.role or (existing.role if existing else ROLE_VIEWER)
        if role not in (ROLE_ADMIN, ROLE_VIEWER):
            print(f"invalid role {role}", file=sys.stderr)
            return 2
        sites = _parse_sites(args.sites) if args.sites else (existing.allowed_sites if existing else [])

        pw_hash = existing.password_hash if existing else None
        must_change = args.force_change
        if not args.entra_only:
            pw = args.password or getpass.getpass(f"password for {email}: ")
            err = policy_error(pw)
            if err:
                print(f"password rejected: {err}", file=sys.stderr)
                return 2
            pw_hash = hash_password(pw)
            # If the operator typed the final password, don't force a change.
            if args.password and not args.force_change:
                must_change = False

        now = int(time.time() * 1000)
        user = User(
            email=email, role=role, allowed_sites=sites, password_hash=pw_hash,
            disabled=args.disabled, must_change_pw=must_change,
            created_ms=(existing.created_ms if existing else now), created_by="seed-cli",
            updated_ms=now, updated_by="seed-cli",
            last_login_ms=(existing.last_login_ms if existing else 0),
        )
        await store.upsert(user)
        action = "updated" if existing else "created"
        kind = "entra" if args.entra_only else "local"
        print(f"{action} {kind} {role} {email} sites={','.join(sites) or '-'} "
              f"force_change={must_change} disabled={args.disabled}")
        return 0
    finally:
        await store.close()


def main() -> int:
    p = argparse.ArgumentParser(description="Manage admin dashboard users.")
    p.add_argument("--email")
    p.add_argument("--role", choices=[ROLE_ADMIN, ROLE_VIEWER])
    p.add_argument("--sites", help="'*' / 'all', or comma list e.g. Shaw,Patrick")
    p.add_argument("--password", help="omit to be prompted (not echoed)")
    p.add_argument("--entra-only", action="store_true",
                   help="no password; user authenticates via Entra, record only authorizes")
    p.add_argument("--force-change", dest="force_change", action="store_true", default=True,
                   help="require password change on first login (default)")
    p.add_argument("--no-force-change", dest="force_change", action="store_false")
    p.add_argument("--disabled", action="store_true")
    p.add_argument("--delete", action="store_true")
    p.add_argument("--list", action="store_true")
    return asyncio.run(_run(p.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
