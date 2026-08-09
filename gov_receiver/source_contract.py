"""Pure government packet metadata contract shared by both Blob adapters.

This module must remain free of Redis, Azure clients, and environment reads so
the legacy receiver and Blob Finalizer cannot drift on device naming, geographic
routing, timestamp parsing, or SOH normalization.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping


DEFAULT_GROUP_SITE = {"HI": "Honolulu", "SH": "Shaw"}
DEFAULT_GROUP_US = {"HI": True, "SH": True}
DEFAULT_STATION_LOC = {
    "MV11A": (30.2851, 35.0111, "Israel"),
    "MV12A": (29.5779, 47.4335, "Kuwait"),
    "MV28A": (29.530492, 47.657242, "Kuwait"),
    "MV30A": (30.121124, 34.786727, "Israel"),
    "MV32A": (31.425, 36.7241, "Jordan"),
    "MV35A": (31.522122, 36.54107, "Jordan"),
}


def is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def missing_location(latitude: Any, longitude: Any) -> bool:
    return not (is_number(latitude) and is_number(longitude)) or (
        latitude == 0 and longitude == 0
    )


def device_fallback(group: Any, latitude: Any, longitude: Any) -> str:
    group_name = str(group or "").strip().upper()
    latitude_text = f"{latitude:.2f}" if is_number(latitude) else ""
    longitude_text = f"{longitude:.2f}" if is_number(longitude) else ""
    if not (group_name or latitude_text):
        return "GOV-UNKNOWN"
    suffix = hashlib.sha1(
        f"{group_name}|{latitude_text}|{longitude_text}".encode()
    ).hexdigest()[:6].upper()
    return f"GOV-{group_name}-{suffix}" if group_name else f"GOV-{suffix}"


def parse_start_ms(value: Any) -> int | None:
    """Parse the feed's UTC timestamp with arbitrary fractional precision."""

    if not isinstance(value, str) or not value.strip():
        return None
    date_part, separator, fraction = value.strip().replace("T", " ").partition(".")
    try:
        parsed = datetime.strptime(date_part, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None
    captured_ms = int(parsed.timestamp() * 1000)
    if separator:
        if not fraction.isdigit():
            return None
        captured_ms += int((fraction + "000")[:3])
    return captured_ms


@dataclass(frozen=True)
class GovRoute:
    device_id: str
    site: str
    stream: str
    ring: str
    latitude: float | int | None
    longitude: float | int | None
    altitude: float | int | None


def resolve_site_stream(
    group: Any,
    latitude: float | int,
    longitude: float | int,
    *,
    locate: Callable[[float | int, float | int], Mapping[str, Any]] | None,
    quad_stream: str,
    owa_stream: str,
    group_site: Mapping[str, str] = DEFAULT_GROUP_SITE,
    group_us: Mapping[str, bool] = DEFAULT_GROUP_US,
) -> tuple[str, str]:
    """Resolve the legacy site/ring decision for a usable location."""

    group_name = str(group or "").strip().upper()
    located: Mapping[str, Any] = {}
    if group_name in group_site:
        site = group_site[group_name]
        if group_name in group_us:
            is_us: bool | None = group_us[group_name]
        else:
            located = locate(latitude, longitude) if locate else {}
            is_us = located.get("us")
    else:
        located = locate(latitude, longitude) if locate else {}
        site = str(located.get("site") or "Unknown")
        is_us = located.get("us")
    return site, quad_stream if is_us is True else owa_stream


def resolve_route(
    metadata: Mapping[str, Any],
    *,
    locate: Callable[[float | int, float | int], Mapping[str, Any]] | None,
    quad_stream: str,
    owa_stream: str,
    hold_stream: str,
    null_island_site: str = "Null Island",
    group_site: Mapping[str, str] = DEFAULT_GROUP_SITE,
    group_us: Mapping[str, bool] = DEFAULT_GROUP_US,
    station_locations: Mapping[str, tuple[float, float, str]] = DEFAULT_STATION_LOC,
) -> GovRoute:
    """Resolve trusted device/channel routing without performing side effects."""

    raw_location = metadata.get("location") or {}
    if not isinstance(raw_location, Mapping):
        raw_location = {}
    latitude = raw_location.get("latitude")
    longitude = raw_location.get("longitude")
    altitude = raw_location.get("altitude")
    group = str(metadata.get("group") or "").strip()
    device_id = str(metadata.get("device_id") or "").strip() or device_fallback(
        group, latitude, longitude
    )

    pinned = station_locations.get(device_id)
    if pinned and missing_location(latitude, longitude):
        latitude, longitude, site = pinned
        stream = owa_stream
    elif missing_location(latitude, longitude):
        site = null_island_site
        stream = hold_stream
    else:
        site, stream = resolve_site_stream(
            group,
            latitude,
            longitude,
            locate=locate,
            quad_stream=quad_stream,
            owa_stream=owa_stream,
            group_site=group_site,
            group_us=group_us,
        )

    ring = (
        "quad"
        if stream == quad_stream
        else "hold"
        if stream == hold_stream
        else "owa"
    )
    return GovRoute(
        device_id=device_id,
        site=site,
        stream=stream,
        ring=ring,
        latitude=latitude if is_number(latitude) else None,
        longitude=longitude if is_number(longitude) else None,
        altitude=altitude if is_number(altitude) else None,
    )


def normalize_soh(
    metadata: Mapping[str, Any],
    *,
    captured_ms: int | None,
    latitude: Any,
    longitude: Any,
    altitude: Any,
) -> dict[str, Any] | None:
    """Return the one camelCase ENSCO record used by history/latest/manifest."""

    soh = metadata.get("soh")
    if not isinstance(soh, Mapping) or not soh or captured_ms is None:
        return None
    record: dict[str, Any] = {
        "captured_ms": captured_ms,
        "sohReportedAtMs": captured_ms,
        "deviceType": "ENSCO station",
    }
    battery = soh.get("battery_percent")
    temperature = soh.get("temperature_c")
    if is_number(battery):
        record["batteryPercent"] = int(battery)
    if is_number(temperature):
        record["batteryTemperatureDeciC"] = int(float(temperature) * 10)
    if is_number(latitude):
        record["latitude"] = latitude
    if is_number(longitude):
        record["longitude"] = longitude
    if is_number(altitude):
        record["altitude"] = altitude
    if not missing_location(latitude, longitude):
        record["location"] = {
            "ts": captured_ms,
            "accM": None,
            "lat": latitude,
            "lon": longitude,
        }
    return record
