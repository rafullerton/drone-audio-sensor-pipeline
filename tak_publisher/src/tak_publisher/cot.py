"""Detection event -> Cursor-on-Target (CoT) XML.

Ported from the GCP tak_publisher; ``build_event`` reads the Azure detection
schema (the Redis ``detections`` stream fields) and carries both the AE evidence
and the validator verdict into the CoT remarks.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from xml.etree.ElementTree import Element, SubElement, tostring

_NULL_HAE = "9999999.0"
_NULL_ERR = "9999999"


@dataclass
class CotEvent:
    uid: str
    type: str
    how: str
    time: datetime
    start: datetime
    stale: datetime
    lat: float
    lon: float
    hae: float | None
    ce: float | None
    le: float | None
    callsign: str
    group_name: str
    remarks: str

    def to_xml_bytes(self) -> bytes:
        event = Element(
            "event",
            attrib={
                "version": "2.0",
                "uid": self.uid,
                "type": self.type,
                "time": _iso(self.time),
                "start": _iso(self.start),
                "stale": _iso(self.stale),
                "how": self.how,
            },
        )
        SubElement(
            event,
            "point",
            attrib={
                "lat": f"{self.lat:.6f}",
                "lon": f"{self.lon:.6f}",
                "hae": f"{self.hae:.1f}" if self.hae is not None else _NULL_HAE,
                "ce": f"{self.ce:.1f}" if self.ce is not None else _NULL_ERR,
                "le": f"{self.le:.1f}" if self.le is not None else _NULL_ERR,
            },
        )
        detail = SubElement(event, "detail")
        SubElement(detail, "contact", attrib={"callsign": self.callsign})
        SubElement(detail, "__group", attrib={"name": self.group_name, "role": "Team Member"})
        remarks_el = SubElement(detail, "remarks")
        remarks_el.text = self.remarks
        return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + tostring(event)


def build_event(detection: dict, cot) -> CotEvent | None:
    """Convert a decoded detection dict into a CotEvent. Returns None without a
    usable location — no point, no marker."""
    lat = _safe_float(detection.get("lat"))
    lon = _safe_float(detection.get("lon"))
    if lat is None or lon is None:
        return None

    detection_id = detection.get("detection_id", "")
    device_id = detection.get("device_id", "unknown")
    site_label = detection.get("site") or ""

    ae_score = _safe_float(detection.get("ae_drone_score")) or 0.0
    ae_peak = _safe_float(detection.get("ae_peak")) or 0.0
    # The detections-schema field is still named ganon_correlation for compat; it
    # carries the active validator's (Kilo) score.
    validator_corr = _safe_float(detection.get("ganon_correlation"))
    model_name = detection.get("model_name", "")
    model_version = detection.get("model_version", "")

    detected_at_ms = _safe_int(detection.get("captured_ms")) or _safe_int(detection.get("confirmed_ms")) or 0
    detected_at = (
        datetime.fromtimestamp(detected_at_ms / 1000, tz=timezone.utc)
        if detected_at_ms
        else datetime.now(tz=timezone.utc)
    )
    stale_at = detected_at + timedelta(seconds=cot.stale_seconds)

    remarks_parts = [
        f"Drone audio detection from {device_id}",
        f"AE peak={ae_peak:.2f} score={ae_score:.2f}",
    ]
    if validator_corr is not None:
        remarks_parts.append(f"Validator corr={validator_corr:.2f}")
    remarks_parts.append(f"model={model_name}/{model_version}")
    if site_label:
        remarks_parts.append(f"site={site_label}")

    return CotEvent(
        uid=f"{cot.uid_prefix}.{detection_id or device_id}",
        type=cot.event_type,
        how=cot.how,
        time=detected_at,
        start=detected_at,
        stale=stale_at,
        lat=lat,
        lon=lon,
        hae=None,
        ce=None,
        le=None,
        callsign=device_id,
        group_name=cot.group_name,
        remarks=" | ".join(remarks_parts),
    )


def _safe_float(value) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _safe_int(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _iso(ts: datetime) -> str:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
