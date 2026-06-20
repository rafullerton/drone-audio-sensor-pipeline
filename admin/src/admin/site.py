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
KNOWN_SITES = ["Shaw", "Patrick", "Buffalo Trace", "R&D"]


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
    # Shaw: the device id no longer carries "SHAW" (now ARGOS-SH###) — the site
    # label does ("ARGOS - Shaw AFB …"), so key on the label (or the ARGOS- family).
    if "SHAW" in d or "SHAW" in s or d.startswith("ARGOS-"):
        return "Shaw"
    # GRANITE = Patrick site codeword (opaque device id; real site set server-side).
    if "PATRICK" in d or "PATRICK" in s or d.startswith("GRANITE"):
        return "Patrick"
    # Simulated data keeps its REAL site (e.g. Buffalo Trace) — the "Sim" SOURCE
    # (origin=sim) is the archive-prevention flag, not a reason to hide the site.
    if "BUFFALO TRACE" in s or d.startswith("BLANTONS"):
        return "Buffalo Trace"
    # Webcam + legacy SIM-prefixed test gear group as R&D.
    if o == "webcam" or d.startswith(("WEBCAM", "SIM")):
        return "R&D"
    return site or "—"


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
    # A gateway/relay tag means a phone was RELAYED — this beats the phone-id
    # family (a routed phone still has a PHONE-/GRANITE- id), so check it first.
    if o in ("gateway", "relay", "routed"):
        return "Phone (routed)"
    if d.startswith(("PHONE-", "GRANITE-", "PATRICK-")):
        return "Phone (direct)"
    # Origin-tag fallback (device id didn't pin it).
    if o == "argos":
        return "Pull — QST/Shaw"
    if o == "webcam":
        return "Pull — stream"
    if o == "sim":
        return "Sim (local)"
    if o in ("device", "phone"):
        return "Phone (direct)"
    return "—"
