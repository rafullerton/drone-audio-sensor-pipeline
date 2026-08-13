"""Pending-enrollment store — the persistent backing for the admin "accept phones"
(manual-approval) queue.

A phone that registers without a valid device-bound OTP (Case 2 field claim / Case 3
anomaly) lands here instead of getting production identity. The record carries the
generated public key + a kid-derived **readback** the admin compares against what the
phone shows on its kiosk screen before approving. Cosmos-backed so the queue survives
ingest restarts and is shared across replicas (the old in-memory list was neither).
"""

from __future__ import annotations

import hashlib
import logging
import time

log = logging.getLogger("ingest.pending")


def readback_for(kid: str) -> str:
    """Deterministic human-compare code derived from the kid (e.g. '7A91-C0D4').
    The phone computes the same from its own kid — no server round-trip needed."""
    h = hashlib.sha256(kid.encode()).hexdigest()[:8].upper()
    return f"{h[:4]}-{h[4:]}"


class CosmosPendingStore:
    """Cosmos-backed pending queue (container PK /kid)."""

    def __init__(self, container) -> None:
        self._c = container

    def record(self, *, kid: str, site: str = "", attestation_level: str, reason: str,
               public_key_jwk: dict, model: str = "", app_version: str = "",
               monitor_type: str = "", route: str = "") -> None:
        now = int(time.time())
        try:
            doc = self._c.read_item(kid, partition_key=kid)
            doc["last_seen"] = now
            doc["attempts"] = int(doc.get("attempts", 1)) + 1
            doc["reason"] = reason
            # Refresh the self-reported identity on every sighting. These were written
            # ONLY on first sighting, so a phone whose row predates the field — or that
            # has since been upgraded — kept reporting them forever as empty/stale: an
            # app that learned to send its name still showed up anonymous. Never blank
            # out a known value with an empty one (an older build simply omits them).
            for k, v in (("model", model), ("app_version", app_version),
                         ("monitor_type", monitor_type), ("route", route)):
                if v:
                    doc[k] = v
        except Exception:  # noqa: BLE001 — first sighting
            doc = {
                "id": kid, "kid": kid,
                "site": site,                    # empty until admin assigns at approval
                "attestation_level": attestation_level,
                "reason": reason,
                "public_key_jwk": public_key_jwk,
                "readback": readback_for(kid),
                "model": model, "app_version": app_version,
                "monitor_type": monitor_type, "route": route,
                "status": "pending", "first_seen": now, "last_seen": now, "attempts": 1,
            }
        try:
            self._c.upsert_item(doc)
        except Exception as exc:  # noqa: BLE001 — never let queueing break enrollment
            log.error("pending upsert failed for %s: %s", kid, exc)

    def get(self, kid: str) -> dict | None:
        try:
            return self._c.read_item(kid, partition_key=kid)
        except Exception:  # noqa: BLE001
            return None
