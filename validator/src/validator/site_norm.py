"""Site normalization + org derivation — VENDORED copy of the subset of
admin/src/admin/site.py the validator needs to stamp each confirmed detection.

The validator writes confirmed (Phantom/GANON) detections to the shared Cosmos
`detections` container. At write time it stamps ``site_norm`` (the normalized
site) + ``org`` (the owning org) so the admin can query detections by the
caller's org SERVER-SIDE — ``WHERE c.org = @org`` — instead of over-fetching
fleet-wide and filtering app-side (which starved org-scoped viewers).

``SITE_CODEWORDS`` / ``SITE_ORG`` / ``normalize_site`` / ``org_for`` here are
CHARACTER-IDENTICAL to the admin (admin/site.py) and ingest (ingest/codewords.py)
copies. A drift is a cross-org RBAC leak — RBAC is the ONLY isolation on the
shared container (docs/RBAC_ABAC_KEYCLOAK_DESIGN.md §14.3) — so the behavioral
parity guard (scripts/check_codeword_parity.py, run in CI) asserts all three
agree on every input. Edit all three together. Org is derived SERVER-SIDE from
device_id/site (§14.7) — never trusted from the device, never a per-burst call.

Separate Docker build context => no shared import; kept in sync by the guard.
"""
from __future__ import annotations

SITE_CODEWORDS = {
    "Patrick": "PATRICK",
    "Camp Lejeune": "LEJEUNE",   # codeword renamed from MESO (dropped "Camp"); site name unchanged
    "R&D": "BENCH",
}

DEFAULT_ORG = "Patrick"   # sites not explicitly mapped (US quad + unmapped) -> Patrick
SITE_ORG = {
    "Shaw": "Shaw",
    "Camp Lejeune": "Marine",
    # Jackalope = the OWA-ring / OCONUS gov feed. These are the CURRENT sites; a new
    # OCONUS site is caught by the ring=="owa" rule in org_for (or add it here).
    "Jordan": "Jackalope", "Israel": "Jackalope", "Kuwait": "Jackalope",
    "Germany": "Jackalope", "Saudi Arabia": "Jackalope",
    "Palestinian Territories": "Jackalope",
}

# ── Runtime site/org registry — MIRROR of admin/src/admin/site.py. Admin-created
# sites arrive via the Redis hash `sites:registry` (all three copies read the SAME
# hash so a new site routes end-to-end); the service app reads Redis and calls
# load_site_registry() with plain dicts (this file stays import-free for the parity
# guard). Hardcoded entries ALWAYS win. KEEP load_site_registry IDENTICAL across all
# three copies — a drift is a cross-org leak (§14.3).
_HARDCODED_CODEWORDS = dict(SITE_CODEWORDS)
_HARDCODED_SITE_ORG = dict(SITE_ORG)
_REGISTRY_ORGS: list = []


def load_site_registry(sites: dict | None = None, orgs=None) -> None:
    """Merge admin-created sites into SITE_CODEWORDS + SITE_ORG (hardcoded wins).
    ``sites`` = {name: {"codeword":.., "org":..}}. Idempotent full refresh: resets
    to the hardcoded baseline first, so a removed entry disappears on reload."""
    global _REGISTRY_ORGS
    SITE_CODEWORDS.clear(); SITE_CODEWORDS.update(_HARDCODED_CODEWORDS)
    SITE_ORG.clear(); SITE_ORG.update(_HARDCODED_SITE_ORG)
    _REGISTRY_ORGS = sorted({o for o in (orgs or []) if o})
    for name, info in (sites or {}).items():
        if not name or name in _HARDCODED_CODEWORDS or name in _HARDCODED_SITE_ORG:
            continue  # never override a hardcoded site
        info = info or {}
        if info.get("codeword"):
            SITE_CODEWORDS[name] = info["codeword"]
        if info.get("org"):
            SITE_ORG[name] = info["org"]


def org_for(site: str | None = None, ring: str | None = None) -> str:
    """The org that owns a (normalized) site. Explicit map first; any OWA-ring site
    -> Jackalope; everything else -> DEFAULT_ORG (Patrick, the catch-all)."""
    if site and site in SITE_ORG:
        return SITE_ORG[site]
    if (ring or "").lower() == "owa":
        return "Jackalope"
    return DEFAULT_ORG


def normalize_site(site: str | None = None, device_id: str | None = None,
                   origin: str | None = None) -> str:
    d = (device_id or "").upper()
    s = (site or "").upper()
    o = (origin or "").lower()
    # Phone codeword -> site (opaque device id; <CODEWORD>-<NNN>, no site in id).
    for name, cw in SITE_CODEWORDS.items():
        if d.startswith(cw.upper() + "-") or d == cw.upper():
            return name
    # Legacy: Camp Lejeune's codeword was MESO before the 2026-07-31 rename to
    # LEJEUNE; keep the 8 existing MESO-### phones mapped to the site.
    if d.startswith("MESO-") or d == "MESO":
        return "Camp Lejeune"
    # Shaw: legacy pull sensors carry ARGOS-SH### / "Shaw" in the label.
    if "SHAW" in d or "SHAW" in s or d.startswith("ARGOS-"):
        return "Shaw"
    if "PATRICK" in d or "PATRICK" in s:
        return "Patrick"
    # Honolulu: the gov RedVox/ENSCO blob feed (group "HI" / HNL station ids).
    # Match by group/station ONLY — NOT by origin=="gov": gov stations now get
    # per-station sites (mapped group, or geolocated US-state/country/water when
    # the upload has no group), so a blanket origin match would mislabel every
    # new gov site as Honolulu.
    if s in ("HONOLULU", "HI") or d.startswith("HNL"):
        return "Honolulu"
    # Webcam + legacy SIM-prefixed test gear group as R&D.
    if o == "webcam" or d.startswith(("WEBCAM", "SIM")):
        return "R&D"
    return site or "—"
