"""Known drone flybys (DJI flight tracks) for the Flyby Review page.

A **flyby = a session of DJI flight telemetry** — the drone's real path (lat, lon,
height AGL, speed, heading over time). Bundled per session under
``data/flyby_tracks/*.json`` (pre-decimated from the raw ~10 Hz logs). One session
can contain several take-off/land flights at one place on one day; the ``segments``
array marks the airborne windows so playback goes quiet while the drone is down and
resumes when it comes back online.

Detections are NOT part of a flyby — they're shown only when the operator uploads a
detection file or when Cosmos has detections in the flyby's window (queried by the
route). This module also validates an uploaded detection file (CSV or JSON): it
needs a station and a detection time; lat/lon are used if present, else the station
is resolved via ``data/flyby_sensors.json``. Extra fields are ignored.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("admin.flyby")

BASE_DIR = Path(__file__).parent
TRACK_DIR = BASE_DIR / "data" / "flyby_tracks"
COORDS_FILE = BASE_DIR / "data" / "flyby_sensors.json"

_SENSOR_RE = re.compile(r"SH0\d\d", re.I)
_cache: list[dict] | None = None
_coords_cache: dict[str, dict] | None = None


def _load_coords() -> dict[str, dict]:
    global _coords_cache
    if _coords_cache is None:
        try:
            _coords_cache = json.loads(COORDS_FILE.read_text()).get("sensors", {})
        except Exception as e:  # noqa: BLE001
            log.warning("flyby coords load failed: %s", e)
            _coords_cache = {}
    return _coords_cache


def sensor_key(name: str) -> str:
    """Short SH### key for a Shaw sensor label, else the cleaned uppercase id."""
    m = _SENSOR_RE.search(str(name or "").upper())
    return m.group(0) if m else str(name or "").strip().upper()


def coord_for(name: str) -> dict | None:
    c = _load_coords()
    up = str(name or "").strip().upper()
    return c.get(up) or c.get(sensor_key(name))


def load_flybys(force: bool = False) -> list[dict]:
    """All bundled flyby sessions, newest first. Cached after first load."""
    global _cache
    if _cache is not None and not force:
        return _cache
    out: list[dict] = []
    if TRACK_DIR.is_dir():
        for path in sorted(TRACK_DIR.glob("*.json")):
            try:
                out.append(json.loads(path.read_text()))
            except Exception as e:  # noqa: BLE001 — one bad file shouldn't break the page
                log.warning("flyby track %s failed to load: %s", path.name, e)
    out.sort(key=lambda e: e.get("start_ms", 0), reverse=True)
    _cache = out
    return _cache


def flyby_by_id(fid: str) -> dict | None:
    return next((e for e in load_flybys() if e.get("id") == fid), None)


def flyby_csv(fid: str | None = None) -> str:
    """Flight track(s) as CSV — one flyby (fid) or all. One row per track point."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["FlybyId", "Date", "Site", "TimeUTC", "Lat", "Lon",
                "HeightAGL_ft", "Speed_mph", "Heading_deg"])
    events = [flyby_by_id(fid)] if fid else load_flybys()
    for e in (x for x in events if x):
        for p in e.get("track", []):
            t, lat, lon, agl, spd, hdg = (p + [None] * 6)[:6]
            w.writerow([e["id"], e.get("date"), e.get("site"),
                        datetime.fromtimestamp(t / 1000, timezone.utc).isoformat(),
                        lat, lon, agl, spd, hdg])
    return out.getvalue()


# ── Uploaded detection file (compare overlay) ────────────────────────────────
_STATION_KEYS = ("station", "sensor", "device", "device_id", "site_sensor")
_TIME_KEYS = ("time", "timestamp", "detection_time", "detected_at", "captured_ms",
              "time_ms", "epoch_ms", "start", "starttime", "start_time")
_LAT_KEYS = ("lat", "latitude")
_LON_KEYS = ("lon", "lng", "longitude")


def _coerce_time_ms(val) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        return int(v if v > 1e11 else v * 1000)
    s = str(val).strip()
    if s.replace(".", "", 1).lstrip("-").isdigit():
        v = float(s)
        return int(v if v > 1e11 else v * 1000)
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            d = datetime.strptime(s.replace("Z", "+0000"), fmt)
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return int(d.timestamp() * 1000)
        except ValueError:
            continue
    return None


def _pick(d: dict, keys):
    low = {(k or "").strip().lower(): v for k, v in d.items()}
    for k in keys:
        if k in low and low[k] not in (None, ""):
            return low[k]
    return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_detection_upload(raw: bytes, filename: str = "") -> dict:
    """Validate + normalize an uploaded detection file (CSV or JSON).

    Required per record: a station AND a detection time. lat/lon are used if the file
    carries them, else the station is resolved to a known position. Extra fields are
    ignored. Returns {ok, error?, warnings[], detections[...], count, unlocated[], span}."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    is_json = filename.lower().endswith(".json") or text.lstrip()[:1] in "[{"
    try:
        if is_json:
            data = json.loads(text)
            if isinstance(data, dict):
                data = data.get("detections") or data.get("items") or data.get("data") or [data]
            records = [r for r in data if isinstance(r, dict)]
        else:
            records = list(csv.DictReader(io.StringIO(text)))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"could not parse {'JSON' if is_json else 'CSV'}: {e}",
                "warnings": [], "detections": [], "count": 0, "unlocated": [], "span": None}
    if not records:
        return {"ok": False, "error": "file has no records", "warnings": [],
                "detections": [], "count": 0, "unlocated": [], "span": None}

    sample = records[0]
    has_station = _pick(sample, _STATION_KEYS) is not None
    has_time = _pick(sample, _TIME_KEYS) is not None
    if not has_station or not has_time:
        missing = []
        if not has_station:
            missing.append(f"a station field ({'/'.join(_STATION_KEYS[:3])}…)")
        if not has_time:
            missing.append(f"a detection-time field ({'/'.join(_TIME_KEYS[:4])}…)")
        return {"ok": False, "error": "missing required " + " and ".join(missing)
                + f". Found columns: {', '.join(str(k) for k in sample.keys())}",
                "warnings": [], "detections": [], "count": 0, "unlocated": [], "span": None}

    dets, warnings, unlocated = [], [], set()
    bad_station = bad_time = 0
    for r in records:
        st = _pick(r, _STATION_KEYS)
        tm = _coerce_time_ms(_pick(r, _TIME_KEYS))
        if not st:
            bad_station += 1
            continue
        if tm is None:
            bad_time += 1
            continue
        lat, lon = _num(_pick(r, _LAT_KEYS)), _num(_pick(r, _LON_KEYS))
        if lat is None or lon is None:                 # fall back to station -> position
            c = coord_for(st)
            if c:
                lat, lon = c["lat"], c["lon"]
        located = lat is not None and lon is not None
        if not located:
            unlocated.add(sensor_key(st))
        dets.append({"station": str(st), "key": sensor_key(st), "time_ms": tm,
                     "lat": lat, "lon": lon, "located": located})
    if bad_station:
        warnings.append(f"{bad_station} row(s) had no station and were dropped")
    if bad_time:
        warnings.append(f"{bad_time} row(s) had an unparseable time and were dropped")
    if unlocated:
        warnings.append(f"{len(unlocated)} station(s) have no lat/lon and won't map: "
                        + ", ".join(sorted(unlocated)))
    if not dets:
        return {"ok": False, "error": "no usable rows (every row missing station or time)",
                "warnings": warnings, "detections": [], "count": 0, "unlocated": [], "span": None}
    dets.sort(key=lambda d: d["time_ms"])
    return {"ok": True, "warnings": warnings, "detections": dets, "count": len(dets),
            "unlocated": sorted(unlocated),
            "span": {"start_ms": dets[0]["time_ms"], "end_ms": dets[-1]["time_ms"]}}
