"""Site normalization — VENDORED copy of the subset of admin/src/admin/site.py
that this standalone Job needs (SITE_CODEWORDS + normalize_site).

Kept a copy because the ambient-filler container has no shared import with the
admin package. KEEP SITE_CODEWORDS IN SYNC with admin/site.py (and
ingest/codewords.py) — the codeword→site map decides which site a sensor's
ambient rolls up to. The CI parity guard (scripts/check_codeword_parity.py) only
compares ingest + admin, so this copy is on the honor system: if you add/rename
a site there, mirror it here.
"""
from __future__ import annotations

SITE_CODEWORDS = {
    "Patrick": "PATRICK",
    "Shaw": "IRONWOOD",
    "Buffalo Trace": "COOPER",
    "Camp Lejeune": "MESO",
    "R&D": "BENCH",
}


def normalize_site(site: str | None = None, device_id: str | None = None,
                   origin: str | None = None) -> str:
    d = (device_id or "").upper()
    s = (site or "").upper()
    o = (origin or "").lower()
    for name, cw in SITE_CODEWORDS.items():
        if d.startswith(cw.upper() + "-") or d == cw.upper():
            return name
    if "SHAW" in d or "SHAW" in s or d.startswith("ARGOS-"):
        return "Shaw"
    if "PATRICK" in d or "PATRICK" in s:
        return "Patrick"
    if "BUFFALO TRACE" in s or d.startswith("BLANTONS"):
        return "Buffalo Trace"
    if s in ("HONOLULU", "HI") or d.startswith("HNL"):
        return "Honolulu"
    if o == "webcam" or d.startswith(("WEBCAM", "SIM")):
        return "R&D"
    return site or "—"
