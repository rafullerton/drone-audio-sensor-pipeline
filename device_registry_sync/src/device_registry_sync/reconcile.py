"""Plan registry upserts from the live heartbeat — pure, unit-testable.

The heartbeat hash (``sensors:audio``) is the live fleet: every device that has
delivered audio, with its reported ``lat``/``lon``/``site``/``origin``. This
diffs it against the existing Cosmos ``devices`` docs and returns ONLY the docs
to upsert, with a layered precedence so authored data is never clobbered:

  * device not in the registry        -> create it (``source="heartbeat"``)
  * ``locked: true`` doc              -> never touched
  * curated doc (``source`` is        -> fill only the fields the curator left
    roster/enrollment/etc.)              empty (e.g. an INGEST_DEVICE_MAP entry
                                         with site/origin but no coords gets its
                                         coords from the heartbeat); set curated
                                         values are preserved
  * heartbeat-managed doc             -> track the heartbeat (rewrite lat/lon/
    (``source="heartbeat"``)             site/origin when they change)

Steady state returns ``[]`` (no writes) — only new devices and genuine changes
produce upserts.
"""

from __future__ import annotations

HEARTBEAT_SOURCE = "heartbeat"
_META_KEYS = ("lat", "lon", "site", "origin")


def _coord(v) -> float | None:
    try:
        s = str(v).strip() if v is not None else ""
        return float(s) if s else None
    except (TypeError, ValueError):
        return None


def _hb_meta(hb: dict) -> dict:
    return {
        "lat": _coord(hb.get("lat")),
        "lon": _coord(hb.get("lon")),
        "site": hb.get("site") or None,
        "origin": hb.get("origin") or None,
    }


def plan_upserts(
    heartbeat: dict[str, dict], existing: dict[str, dict], *, now_ms: int
) -> list[dict]:
    """Return the ``devices`` docs to upsert for this reconcile pass."""
    out: list[dict] = []
    for dev, hb in heartbeat.items():
        if not dev:
            continue
        meta = _hb_meta(hb)
        cur = existing.get(dev)

        if cur is None:
            out.append({
                "id": dev,
                "device_id": dev,
                **meta,
                "source": HEARTBEAT_SOURCE,
                "registered_at": now_ms,
                "updated_at": now_ms,
            })
            continue

        if cur.get("locked"):
            continue

        if cur.get("source") not in (None, HEARTBEAT_SOURCE):
            # Curated (roster/enrollment): fill only fields left empty; never
            # overwrite a value the curator set.
            merged = dict(cur)
            changed = False
            for key in _META_KEYS:
                if merged.get(key) in (None, "") and meta[key] not in (None, ""):
                    merged[key] = meta[key]
                    changed = True
            if changed:
                merged["updated_at"] = now_ms
                out.append(merged)
            continue

        # Heartbeat-managed: rewrite when the meta changed.
        current = {k: (_coord(cur.get(k)) if k in ("lat", "lon") else (cur.get(k) or None))
                   for k in _META_KEYS}
        if current != meta:
            out.append({**cur, **meta, "updated_at": now_ms})
    return out
