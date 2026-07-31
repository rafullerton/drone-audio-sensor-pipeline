"""Site -> phone codeword map for device-id assignment.

A phone's device id is ``<CODEWORD>-<NNN>`` — the SITE NAME IS NEVER EMBEDDED in
the id; each site has one opaque codeword instead (GRANITE = Patrick, etc.). The
OTP carries the site; redemption stamps ``<codeword>-<seq>``.

KEEP IN SYNC with admin/src/admin/site.py::SITE_CODEWORDS (separate service, no
shared import — drift guarded by scripts/check_codeword_parity.py in
python-check.yml). To add a site: add a row here AND there, and add the codeword
(with a trailing "-") to INGEST_ENFORCE_SIGNED_PREFIXES so its bursts stay signed.
See docs/GLOSSARY.md for the codeword->real-site table.
"""

from __future__ import annotations

SITE_CODEWORDS = {
    "Patrick": "PATRICK",
    "Camp Lejeune": "LEJEUNE",   # codeword renamed from MESO (dropped "Camp"); site name unchanged
    "R&D": "BENCH",
}
# Retired 2026-07-31: Shaw's IRONWOOD codeword (Shaw is now the SH### gov feed) and
# Buffalo Trace's COOPER (dead R&D). Existing MESO-### Camp Lejeune phones keep
# working via the enrollment registry + the admin normalize_site legacy alias.


def codeword_for(site: str) -> str:
    """The phone-id codeword for a site (case-insensitive). Falls back to the
    space-stripped uppercased site name so an unmapped site still yields a usable
    prefix rather than crashing redemption."""
    key = (site or "").strip()
    for name, cw in SITE_CODEWORDS.items():
        if name.lower() == key.lower():
            return cw
    return key.upper().replace(" ", "")
