"""Shaw (Argos SH-series) station roster — public Argos positions.

Ported from the GCP bridge roster; keyed on the short SH id. Used to set
lat/lon + site label on each burst so the detection map + admin render.
"""

from __future__ import annotations

# short_id -> (latitude, longitude, site_label)
STATIONS: dict[str, tuple[float, float, str]] = {
    "SH000": (28.160115, -80.666448, "ARGOS - Patrick SFB FL outlier, sensor SH000"),
    "SH002": (33.989119, -80.454027, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH002"),
    "SH003": (33.974757, -80.445196, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH003"),
    "SH004": (33.968807, -80.447180, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH004"),
    "SH005": (33.985686, -80.455629, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH005"),
    "SH006": (33.963007, -80.466037, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH006"),
    "SH007": (33.965554, -80.445582, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH007"),
    "SH008": (33.977136, -80.447279, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH008"),
    "SH009": (33.990082, -80.461216, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH009"),
    "SH010": (33.987692, -80.459884, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH010"),
    "SH011": (33.969347, -80.441949, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH011"),
    "SH012": (33.969537, -80.464734, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH012"),
    "SH013": (33.965186, -80.449219, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH013"),
    "SH014": (33.961795, -80.469965, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH014"),
    "SH015": (33.969073, -80.443608, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH015"),
    "SH016": (33.971952, -80.442491, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH016"),
    "SH018": (33.964338, -80.463149, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH018"),
    "SH019": (33.988624, -80.462155, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH019"),
    "SH020": (33.972045, -80.462618, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH020"),
    "SH021": (33.960408, -80.491111, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH021"),
    "SH022": (33.990671, -80.457454, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH022"),
    "SH023": (33.992547, -80.459717, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH023"),
    "SH025": (33.964708, -80.459982, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH025"),
    "SH026": (33.988703, -80.463282, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH026"),
    "SH028": (33.967981, -80.466179, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH028"),
    "SH030": (33.974764, -80.460174, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH030"),
    "SH090": (33.972415, -80.444362, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH090"),
    "SH091": (33.835432, -80.492937, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH091"),
    "SH092": (33.834149, -80.492558, "ARGOS - Shaw AFB / Sumter SC cluster, sensor SH092"),
    "SH095": (28.160118, -80.666432, "ARGOS - Patrick SFB FL outlier, sensor SH095"),
    "SH096": (33.160231, -80.664953, "ARGOS - south SC outlier, sensor SH096"),
    "SH097": (28.168856, -80.657836, "ARGOS - Patrick SFB FL outlier, sensor SH097"),
    "SH098": (28.160711, -80.666396, "ARGOS - Patrick SFB FL outlier, sensor SH098"),
}


def device_id_for(short_id: str) -> str:
    """ARGOS-SH### device id from a raw Argos sensor id. The site label (carried
    separately, e.g. "ARGOS - Shaw AFB …") keeps "Shaw"; the device id does NOT —
    a captured/inspected device shouldn't name its site."""
    s = short_id.upper()
    if not s.startswith("SH"):
        s = "SH" + s
    return f"ARGOS-{s}"


def location_for(short_id: str) -> tuple[float, float, str] | None:
    return STATIONS.get(short_id.upper())
