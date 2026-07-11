"""Offline lat/lon → default site name for gov stations with no group.

Policy (set 2026-07-04): when an upload's JSON has no `group`, derive the site
from the station's location — the **US state** name; a **country** name outside
the US; an **ocean / water body** when the point is too far from land. Entirely
offline (gov cloud — no external geocoding calls): `reverse_geocoder` ships its
own gazetteer (nearest populated place + admin1 + country code) and water is
inferred when that nearest place is > WATER_KM away, named from a coarse
bounding-box table of seas/oceans.

No location at all → "Unknown".
"""

from __future__ import annotations

import logging
import math

log = logging.getLogger("gov_receiver")

WATER_KM = 100.0  # nearest gazetteer place farther than this → open water

# Minimal cc → country display name for codes we plausibly see; anything else
# falls back to the ISO code itself (still a usable, groupable site label).
_COUNTRIES = {
    "US": "United States", "CA": "Canada", "MX": "Mexico", "GB": "United Kingdom",
    "UA": "Ukraine", "PL": "Poland", "DE": "Germany", "RO": "Romania",
    "LT": "Lithuania", "LV": "Latvia", "EE": "Estonia", "FI": "Finland",
    "NO": "Norway", "SE": "Sweden", "JP": "Japan", "KR": "South Korea",
    "PH": "Philippines", "AU": "Australia", "IL": "Israel", "SA": "Saudi Arabia",
    "AE": "UAE", "QA": "Qatar", "KW": "Kuwait", "BH": "Bahrain", "IQ": "Iraq",
    "TR": "Turkey", "GR": "Greece", "IT": "Italy", "ES": "Spain", "FR": "France",
    "PT": "Portugal", "IS": "Iceland", "IE": "Ireland", "NL": "Netherlands",
    "BE": "Belgium", "DK": "Denmark", "CZ": "Czechia", "SK": "Slovakia",
    "HU": "Hungary", "BG": "Bulgaria", "MD": "Moldova", "GE": "Georgia",
    "TW": "Taiwan", "TH": "Thailand", "VN": "Vietnam", "MY": "Malaysia",
    "SG": "Singapore", "ID": "Indonesia", "IN": "India", "PK": "Pakistan",
    "PS": "Palestinian Territories",
    "EG": "Egypt", "JO": "Jordan", "PA": "Panama", "CO": "Colombia",
    "BR": "Brazil", "CL": "Chile", "PE": "Peru", "AR": "Argentina",
    "GU": "Guam", "PR": "Puerto Rico", "VI": "US Virgin Islands",
    "MP": "Northern Mariana Islands", "AS": "American Samoa",
}

# Named seas/gulfs first (order matters), then broad-ocean fallback.
# (name, lat_min, lat_max, lon_min, lon_max)
_SEAS = [
    ("Gulf of Mexico",   18, 31,  -98,  -81),
    ("Caribbean Sea",     8, 22,  -89,  -59),
    ("Mediterranean Sea", 30, 46,   -6,   37),
    ("Black Sea",        40, 48,   27,   42),
    ("Baltic Sea",       53, 66,    9,   30),
    ("North Sea",        51, 62,   -4,    9),
    ("Red Sea",          12, 30,   32,   44),
    ("Persian Gulf",     23, 31,   47,   57),
    ("Arabian Sea",       5, 25,   55,   75),
    ("Bay of Bengal",     5, 22,   80,   95),
    ("South China Sea",   0, 23,  105,  121),
    ("East China Sea",   23, 33,  118,  131),
    ("Sea of Japan",     34, 52,  127,  142),
    ("Bering Sea",       52, 66,  162,  180),
    ("Gulf of Alaska",   52, 61, -160, -135),
]


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _water_body(lat: float, lon: float) -> str:
    for name, la0, la1, lo0, lo1 in _SEAS:
        if la0 <= lat <= la1 and lo0 <= lon <= lo1:
            return name
    if lat > 66:
        return "Arctic Ocean"
    if lat < -60:
        return "Southern Ocean"
    if -70 <= lon <= 25:
        return "North Atlantic" if lat >= 0 else "South Atlantic"
    if 25 < lon <= 146.5 and lat < 25:
        return "Indian Ocean"
    return "North Pacific" if lat >= 0 else "South Pacific"


def locate(lat, lon) -> dict:
    """{"site": <name>, "us": True|False|None} for a station location.

    site: US state / country / water body; "Unknown" without usable location.
    us:   True only for the 50 states + DC (cc == "US"); False for foreign,
          territories (GU/PR/VI/… have their own ISO codes), and open water;
          None when location is missing/failed (caller picks the default ring).
    """
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return {"site": "Unknown", "us": None}
    try:
        import reverse_geocoder as rg
        hit = rg.search((float(lat), float(lon)), mode=1)[0]
        d_km = _haversine_km(float(lat), float(lon), float(hit["lat"]), float(hit["lon"]))
        if d_km > WATER_KM:
            return {"site": _water_body(float(lat), float(lon)), "us": False}
        if hit["cc"] == "US":
            return {"site": hit["admin1"] or "United States", "us": True}
        return {"site": _COUNTRIES.get(hit["cc"], hit["cc"]), "us": False}
    except Exception as e:  # noqa: BLE001 — geolocation must never drop a burst
        log.warning("geo_site failed for (%s, %s): %s", lat, lon, e)
        return {"site": "Unknown", "us": None}


def site_for_location(lat, lon) -> str:
    return locate(lat, lon)["site"]
