"""Plan registry upserts from the live heartbeat — pure, unit-testable.

The heartbeat hash (``sensors:audio``) is the live fleet: every device that has
delivered audio, with its reported ``lat``/``lon``/``site``/``origin``. This
diffs it against the existing Cosmos ``devices`` docs and returns ONLY the docs
to upsert, with a layered precedence so authored data is never clobbered:

  * ``origin`` in ``skip_origins`` (sim) -> never registered (mirrors the
    archiver's SKIP_ORIGINS; the sim/load-test fleet is ephemeral)
  * device not in the registry        -> create it (``source="heartbeat"``)
  * ``locked: true`` doc              -> never touched
  * curated doc (``source`` is        -> fill only the fields the curator left
    anything other than "heartbeat",     empty (e.g. coords); set values stay.
    incl. missing/None)                  Missing source defaults to curated so a
                                         future writer that omits it is safe.
  * heartbeat-managed doc             -> track the heartbeat, BUT an empty
    (``source="heartbeat"``)             heartbeat field never nulls a known
                                         value (a coordless burst keeps coords)

Steady state returns ``[]`` (no writes) — only new devices and genuine changes
produce upserts.
"""

from __future__ import annotations

HEARTBEAT_SOURCE = "heartbeat"
# Origins whose devices are ephemeral and must NOT be registered — matches the
# archiver's ARCHIVER_SKIP_ORIGINS (sim bursts are acked+dropped, never archived).
DEFAULT_SKIP_ORIGINS = frozenset({"sim"})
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


def _cur_value(cur: dict, key: str):
    return _coord(cur.get(key)) if key in ("lat", "lon") else (cur.get(key) or None)


def plan_upserts(
    heartbeat: dict[str, dict],
    existing: dict[str, dict],
    *,
    now_ms: int,
    skip_origins=DEFAULT_SKIP_ORIGINS,
) -> list[dict]:
    """Return the ``devices`` docs to upsert for this reconcile pass."""
    out: list[dict] = []
    for dev, hb in heartbeat.items():
        if not dev:
            continue
        meta = _hb_meta(hb)
        if (meta["origin"] or "").lower() in skip_origins:
            continue  # ephemeral (sim / load-test) — never registered

        cur = existing.get(dev)
        if cur is None:
            # Shape mirrors the seed's build_registry_docs so the container holds
            # one consistent doc shape.
            out.append({
                "id": dev,
                "device_id": dev,
                "site": meta["site"],
                "lat": meta["lat"],
                "lon": meta["lon"],
                "alt": None,
                "origin": meta["origin"],
                "device_type": None,
                "status": "active",
                "source": HEARTBEAT_SOURCE,
                "registered_at": now_ms,
                "updated_at": now_ms,
            })
            continue

        if cur.get("locked"):
            continue

        # Only docs WE created are heartbeat-managed; anything else (roster /
        # enrollment / a source-less hand edit) is curated and preserved.
        managed = cur.get("source") == HEARTBEAT_SOURCE
        merged = dict(cur)
        changed = False
        for key in _META_KEYS:
            new = meta[key]
            if new in (None, ""):
                continue  # an empty heartbeat field never clobbers a known value
            current = _cur_value(cur, key)
            if managed:
                if current != new:
                    merged[key] = new
                    changed = True
            elif current in (None, ""):  # curated: fill only the gaps
                merged[key] = new
                changed = True
        if changed:
            merged["updated_at"] = now_ms
            out.append(merged)
    return out
