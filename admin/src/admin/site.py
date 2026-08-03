"""Site normalization for the admin views.

The raw `site` field is a per-device label ("Patrick (phone 3)", "ARGOS - Shaw
AFB / Sumter SC cluster, sensor SH009", …), so the GCP "sites" grouping was lost.
This maps every record to a clean site at READ time — covering historical AND new
data with no producer/twin change:

  - anything SH / Shaw related            -> "Shaw"
  - Patrick phones / GRANITE codeword     -> "Patrick"   (a real site, Patrick SFB)
  - webcam / sim test gear                -> "R&D"
  - otherwise: the raw label, or "—"

Site CODEWORDS: phones now carry an opaque codeword device id (e.g. GRANITE-003)
instead of a site-naming id, and don't send a site label — ingest stamps the
real site server-side. The codeword->site mapping is kept here too so a record
groups correctly even if it reaches the admin by device id alone.

Extend the rules here as real sites are added.
"""

from __future__ import annotations

import re

# ── Sites & their phone codewords ─────────────────────────────────────────────
# A phone's device id is <CODEWORD>-<NNN> — the SITE NAME IS NEVER EMBEDDED in the
# id; each site has one opaque codeword instead (GRANITE = Patrick, etc.).
#
# TO ADD A NEW SITE: add one row here, then add its codeword (with a trailing "-")
# to the ingest container's INGEST_ENFORCE_SIGNED_PREFIXES env var so that site's
# phone bursts stay signature-enforced. Keep this dict in sync with the copy in
# ingest/src/ingest/codewords.py (separate service, no shared import — drift
# guarded by scripts/check_codeword_parity.py in python-check.yml). Codeword ->
# real-site table: docs/GLOSSARY.md.
SITE_CODEWORDS = {
    "Patrick": "PATRICK",
    "Camp Lejeune": "LEJEUNE",   # codeword renamed from MESO (dropped "Camp"); site name unchanged
    "R&D": "BENCH",
}
# Retired 2026-07-31: Shaw's IRONWOOD phone codeword (Shaw is now the SH### gov
# feed — see FEED_SITES) and Buffalo Trace's COOPER (a dead R&D effort). The 8
# legacy MESO-### Camp Lejeune phones keep mapping via normalize_site below.

# Feed sites — token-auth feeders with NO phone codeword (a device delivers here
# via a bridge/blob, not a signed phone). They're still first-class sites for
# grouping + RBAC; normalize_site maps their records by device-id / origin below.
#   Shaw: the SH### gov feed (origin "gov"); was a phone-codeword site (IRONWOOD)
#             but is delivered via the gov feed now — codeword retired 2026-07-31.
#   Honolulu: the gov RedVox/ENSCO blob feed (group "HI", HNL station ids, origin
#             "gov"; gov_receiver maps group->site).
#   Null Island: catch-all for stations with no usable position (0/0 or missing)
#             that have no fixed-location override — gov_receiver bins them here
#             and ARCHIVES ONLY (no detection). Named for the 0N/0E point.
FEED_SITES = ["Shaw", "Honolulu", "Null Island"]

# Canonical sites an operator can be granted in the admin RBAC. normalize_site
# maps every record into one of these (or a raw label / "—").
KNOWN_SITES = list(SITE_CODEWORDS) + FEED_SITES


def codeword_for(site: str) -> str:
    """The phone-id codeword for a site (case-insensitive). Falls back to the
    space-stripped uppercased site name so an unmapped site still yields a usable
    prefix rather than crashing approval."""
    key = (site or "").strip()
    for name, cw in SITE_CODEWORDS.items():
        if name.lower() == key.lower():
            return cw
    return key.upper().replace(" ", "")


def filter_by_site(rows: list[dict], principal, *, key: str = "site") -> list[dict]:
    """Drop rows whose (already-normalized) site the principal can't see. An
    admin / ``["*"]`` principal sees everything. Rows are expected to have run
    through normalize_site already (the repos do this at read time).

    This is the single visibility gate: it ALSO applies org scope (filter_by_org),
    so a row is visible only if the caller can see BOTH its site and its owning
    org. Org filtering is a no-op for ``allowed_orgs == ["*"]`` (super-users), so
    existing all-orgs users are unaffected."""
    rows = filter_by_org(rows, principal, site_key=key)   # org scope first
    if principal is None or principal.sees_all:
        return rows
    allowed = set(principal.allowed_sites)
    return [r for r in rows if r.get(key) in allowed]


# ── Orgs — a site's owning organization (branch / tenant) ─────────────────────
# Phase-1 identity layer: a user's ``allowed_orgs`` scopes what they can see, and
# (later) per-org pipeline routing/reporting keys off the same map. 1:N — a site
# belongs to exactly one org. See docs/RBAC_ABAC_KEYCLOAK_DESIGN.md §14. This is
# the org MAP + read-time helpers only; NOT yet wired into detection routing.
ALL_ORGS = "*"
# "Azure" is an INFRA/access org, not a site owner (no SITE_ORG entry, org_for never
# returns it) — it gates the Pipeline Status (Azure cloud) view for admins who carry it.
AZURE_ORG = "Azure"
KNOWN_ORGS = ["Patrick", "Shaw", "Marine", "Jackalope", AZURE_ORG]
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

# ── Runtime site/org registry (admin-created, shared via the Redis hash
# `sites:registry`; ALL THREE parity copies read the SAME hash so a new site routes
# end-to-end). Hardcoded entries ALWAYS win — the registry only ADDS. This block is
# dependency-free (the parity guard loads each copy in isolation): the Redis read
# lives in the service app, which calls load_site_registry() with plain dicts.
# KEEP load_site_registry IDENTICAL across admin/site.py, ingest/codewords.py, and
# validator/site_norm.py (a drift is a cross-org leak — §14.3). ──────────────────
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


def known_sites() -> list[str]:
    """Hardcoded + registry sites (for the admin pickers), dedup, hardcoded first."""
    return list(dict.fromkeys(list(SITE_CODEWORDS) + FEED_SITES))


def known_orgs() -> list[str]:
    """Assignable orgs for a site (excludes the Azure infra org, which owns no
    site): hardcoded site-owning orgs + any org referenced by / created in the
    registry."""
    return sorted((set(KNOWN_ORGS) - {AZURE_ORG}) | set(SITE_ORG.values()) | set(_REGISTRY_ORGS))


def org_for(site: str | None = None, ring: str | None = None) -> str:
    """The org that owns a (normalized) site. Explicit map first; any OWA-ring site
    -> Jackalope; everything else -> DEFAULT_ORG (Patrick, the catch-all)."""
    if site and site in SITE_ORG:
        return SITE_ORG[site]
    if (ring or "").lower() == "owa":
        return "Jackalope"
    return DEFAULT_ORG


def filter_by_org(rows: list[dict], principal, *, site_key: str = "site") -> list[dict]:
    """Drop rows whose owning org the principal can't see. A principal with
    ``allowed_orgs == ["*"]`` (the default — no org restriction) sees everything.
    Org is derived from each row's (already-normalized) site via ``org_for`` — no
    stored org field required. Mirrors ``filter_by_site``; NOT yet wired into views."""
    if principal is None or getattr(principal, "sees_all_orgs", True):
        return rows
    allowed = set(principal.allowed_orgs)
    return [r for r in rows if org_for(r.get(site_key)) in allowed]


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


_SHAW_ALIAS = re.compile(r"^(?:ARGOS-)?(?:SHAW-)?SH(\d+)$")


def canonical_sensor_id(device_id: str | None) -> str:
    """Collapse the Shaw/ARGOS sensor id-aliases to a canonical ``SH###``.

    One physical Shaw sensor appears under three device_id formats over time —
    ``ARGOS-SHAW-SH006`` (early bridge), ``ARGOS-SH006``, and ``SH006`` (QST-direct)
    — which splits its audio / manifests / metadata across three identities. Map all
    three to ``SH006`` so they resolve to ONE sensor. Non-Shaw ids pass through
    unchanged (returned verbatim, original casing preserved)."""
    d = (device_id or "").strip().upper()
    m = _SHAW_ALIAS.match(d)
    if m:
        return f"SH{int(m.group(1)):03d}"
    return device_id or ""


def classify_routing(origin: str | None = None, device_id: str | None = None) -> str:
    """How a sensor's audio *reaches* the pipeline (the delivery model), derived
    at read time from the burst's ``origin`` tag + device-id family. Distinct
    from ``site`` (where it is) — this is *how it got here*:

      - **Phone (direct)**   real phone POSTs straight to ``ingest``
      - **Phone (routed)**   relayed through a middle-man gateway in another
                             cloud/VPC (tag the gateway feeder ``origin=gateway``)
      - **Pull — QST/Shaw**  shaw_bridge pulls windows from the upstream QST API
      - **Pull — stream**    webcam_bridge pulls a live public stream
      - **Sim (local)**      the in-cluster simulator (fake-phone fleet)

    Extend the rules as new feeder types are added.
    """
    o = (origin or "").strip().lower()
    d = (device_id or "").strip().upper()
    # Unambiguous device-id families first (sim/stream/QST never route via a gateway).
    if d.startswith(("BLANTONS-", "DRONE-SENSOR-")):
        return "Sim (local)"
    if d.startswith("WEBCAM-"):
        return "Pull — stream"
    if d.startswith("ARGOS-"):
        return "Pull — QST/Shaw"
    if d.startswith("HNL"):
        return "Moonraker"
    # Multivox network stations: audio-only ENSCO feeders (MV#### ids) that report
    # no self-SoH — their health comes from a co-located Gauger monitor. Tag the
    # source as the hardware family rather than the generic gov-blob delivery model.
    if d.startswith("MV"):
        return "Multivox"
    # A gateway/relay tag means a phone was RELAYED — this beats the phone-id
    # family (a routed phone still has a PHONE-/GRANITE- id), so check it first.
    if o in ("gateway", "relay", "routed"):
        return "Phone (routed)"
    if d.startswith(("PHONE-", "PATRICK-")) or any(
            d.startswith(cw.upper() + "-") for cw in SITE_CODEWORDS.values()):
        return "Phone (direct)"
    # Origin-tag fallback (device id didn't pin it).
    if o == "argos":
        return "Pull — QST/Shaw"
    if o in ("gov", "gov-noarchive"):
        return "Moonraker"
    if o == "webcam":
        return "Pull — stream"
    if o == "sim":
        return "Sim (local)"
    if o in ("device", "phone"):
        return "Phone (direct)"
    return "—"
