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

# Canonical sites an operator can be granted in the admin RBAC. normalize_site
# maps every record into one of these (or a raw label / "—"). Extend alongside
# the rules below as real sites are added.
KNOWN_SITES = ["Shaw", "Patrick", "R&D"]


def filter_by_site(rows: list[dict], principal, *, key: str = "site") -> list[dict]:
    """Drop rows whose (already-normalized) site the principal can't see. An
    admin / ``["*"]`` principal sees everything. Rows are expected to have run
    through normalize_site already (the repos do this at read time)."""
    if principal is None or principal.sees_all:
        return rows
    allowed = set(principal.allowed_sites)
    return [r for r in rows if r.get(key) in allowed]


def normalize_site(site: str | None = None, device_id: str | None = None,
                   origin: str | None = None) -> str:
    d = (device_id or "").upper()
    s = (site or "").upper()
    o = (origin or "").lower()
    if "SHAW" in d or "SHAW" in s:
        return "Shaw"
    # GRANITE = Patrick site codeword (opaque device id; real site set server-side).
    if "PATRICK" in d or "PATRICK" in s or d.startswith("GRANITE"):
        return "Patrick"
    if o in ("webcam", "sim") or d.startswith(("WEBCAM", "SIM")):
        return "R&D"
    return site or "—"
