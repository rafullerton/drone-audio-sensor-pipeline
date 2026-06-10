"""Password hashing (Argon2id) + a policy check.

Argon2id is the current best-practice memory-hard KDF. Since the SCIF-resident
local admins log in with a password as the ONLY factor, the policy here is the
first line of defense — keep it strict.
"""

from __future__ import annotations

import re

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

# Defaults are argon2-cffi's sensible interactive params; tune via env if needed.
_ph = PasswordHasher()

MIN_LEN = 14  # SCIF single-factor: long passphrase floor


def hash_password(plain: str) -> str:
    return _ph.hash(plain)


def verify_password(stored_hash: str | None, plain: str) -> bool:
    if not stored_hash:
        return False
    try:
        return _ph.verify(stored_hash, plain)
    except (VerifyMismatchError, InvalidHashError, Exception):
        return False


def needs_rehash(stored_hash: str) -> bool:
    try:
        return _ph.check_needs_rehash(stored_hash)
    except Exception:
        return False


def policy_error(plain: str) -> str | None:
    """Return a human reason the password is rejected, or None if acceptable."""
    if len(plain) < MIN_LEN:
        return f"must be at least {MIN_LEN} characters"
    classes = sum(bool(re.search(p, plain)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^\w\s]"))
    if classes < 3:
        return "must mix at least 3 of: lower, upper, digit, symbol"
    if re.search(r"(.)\1\1", plain):
        return "no character repeated 3+ times in a row"
    return None
