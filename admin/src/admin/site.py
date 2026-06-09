"""Site normalization for the admin views.

The raw `site` field is a per-device label ("Patrick (phone 3)", "ARGOS - Shaw
AFB / Sumter SC cluster, sensor SH009", …), so the GCP "sites" grouping was lost.
This maps every record to a clean site at READ time — covering historical AND new
data with no producer/twin change:

  - anything SH / Shaw related            -> "Shaw"
  - Patrick phones                        -> "Patrick"   (a real site, Patrick SFB)
  - webcam / sim test gear                -> "R&D"
  - otherwise: the raw label, or "—"

Extend the rules here as real sites are added.
"""

from __future__ import annotations


def normalize_site(site: str | None = None, device_id: str | None = None,
                   origin: str | None = None) -> str:
    d = (device_id or "").upper()
    s = (site or "").upper()
    o = (origin or "").lower()
    if "SHAW" in d or "SHAW" in s:
        return "Shaw"
    if "PATRICK" in d or "PATRICK" in s:
        return "Patrick"
    if o in ("webcam", "sim") or d.startswith(("WEBCAM", "SIM")):
        return "R&D"
    return site or "—"
