"""Known-flyby ground truth for the Flyby Review page.

Loads the bundled flyby CSVs (`data/flybys/*.csv`) — one file per collection day,
rows of ``Sensor, StartTime(Z), EndTime(Z), Detection`` — and turns them into
map-ready **flyby events**: the CSV carries only a wall-clock time per row, so the
date comes from the filename (``MMDDYYYY``) and is combined with the Z time into an
absolute UTC epoch. Rows are grouped into distinct passes by a time gap, and each
sensor is resolved to a fixed position from ``data/flyby_sensors.json`` (sourced
from the Cosmos `devices` registry). A flyby with no locatable sensor is skipped
(per product rule) — everything renders on the map or not at all.

Also validates an operator-uploaded detection file (CSV or JSON) for the compare
overlay: it must carry a station and a detection time; extra fields are ignored.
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
FLYBY_DIR = BASE_DIR / "data" / "flybys"
COORDS_FILE = BASE_DIR / "data" / "flyby_sensors.json"

# A new pass starts when a row begins this many seconds after the running event's
# last detection end. The sample data has passes ~30 min apart, so 5 min is safe.
_GROUP_GAP_S = 300
_SENSOR_RE = re.compile(r"SH0\d\d", re.I)
_DATE_RE = re.compile(r"(\d{2})(\d{2})(\d{4})")   # MMDDYYYY anywhere in the filename

_cache: list[dict] | None = None
_coords_cache: dict[str, dict] | None = None


def _load_coords() -> dict[str, dict]:
    global _coords_cache
    if _coords_cache is None:
        try:
            _coords_cache = json.loads(COORDS_FILE.read_text()).get("sensors", {})
        except Exception as e:  # noqa: BLE001 — no coords => flybys just can't map
            log.warning("flyby coords load failed: %s", e)
            _coords_cache = {}
    return _coords_cache


def sensor_key(name: str) -> str:
    """Normalize any sensor label to the short SH### key the coords use."""
    m = _SENSOR_RE.search(str(name or "").upper())
    return m.group(0) if m else str(name or "").strip().upper()


def coord_for(name: str) -> dict | None:
    return _load_coords().get(sensor_key(name))


def _date_from_filename(fname: str) -> str | None:
    m = _DATE_RE.search(fname)
    if not m:
        return None
    mm, dd, yyyy = m.groups()
    try:
        return datetime(int(yyyy), int(mm), int(dd), tzinfo=timezone.utc).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _time_to_ms(date: str, hhmmss: str) -> int | None:
    """(date 'YYYY-MM-DD', 'HH:MM:SS.mmm' UTC) -> epoch ms."""
    s = (hhmmss or "").strip()
    if not s:
        return None
    try:
        h, m, rest = s.split(":")
        sec = float(rest)
        d = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return int(d.timestamp() * 1000) + int(((int(h) * 3600 + int(m) * 60) * 1000) + sec * 1000)
    except (ValueError, AttributeError):
        return None


def _parse_file(path: Path) -> list[dict]:
    """One CSV -> flat list of {sensor, start_ms, end_ms, detection} rows (UTC)."""
    date = _date_from_filename(path.name)
    if not date:
        log.warning("flyby file %s: no MMDDYYYY date in name — skipped", path.name)
        return []
    rows: list[dict] = []
    with path.open(newline="") as f:
        for r in csv.DictReader(f):
            # Tolerant header lookup (Sensor / StartTime(Z) / EndTime(Z) / Detection).
            g = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
            sensor = g.get("sensor") or g.get("station") or ""
            start = _time_to_ms(date, g.get("starttime(z)") or g.get("starttime") or g.get("start"))
            end = _time_to_ms(date, g.get("endtime(z)") or g.get("endtime") or g.get("end"))
            if not sensor or start is None:
                continue
            rows.append({"sensor": sensor.upper(), "start_ms": start,
                         "end_ms": end if end is not None else start,
                         "detection": g.get("detection") or ""})
    return rows


def _group(rows: list[dict], date: str) -> list[dict]:
    """Cluster a day's rows into passes by the inter-detection gap."""
    events: list[dict] = []
    cur: list[dict] | None = None
    cur_end = 0
    for row in sorted(rows, key=lambda x: x["start_ms"]):
        if cur is None or row["start_ms"] - cur_end > _GROUP_GAP_S * 1000:
            cur = []
            events.append(cur)
        cur.append(row)
        cur_end = max(cur_end, row["end_ms"])
    return [_build_event(date, grp) for grp in events]


def _build_event(date: str, rows: list[dict]) -> dict:
    start = min(r["start_ms"] for r in rows)
    end = max(r["end_ms"] for r in rows)
    per_sensor: dict[str, dict] = {}
    unlocated: set[str] = set()
    for r in rows:
        key = sensor_key(r["sensor"])
        c = coord_for(r["sensor"])
        if c is None:
            unlocated.add(key)
            continue
        s = per_sensor.setdefault(key, {"sensor": key, "lat": c["lat"], "lon": c["lon"], "windows": []})
        s["windows"].append({"start_ms": r["start_ms"], "end_ms": r["end_ms"],
                             "detection": r["detection"]})
    sensors = sorted(per_sensor.values(), key=lambda x: x["sensor"])
    lats = [s["lat"] for s in sensors]
    lons = [s["lon"] for s in sensors]
    dts = sorted({r["detection"] for r in rows if r["detection"]})
    hhmm = datetime.fromtimestamp(start / 1000, timezone.utc).strftime("%H:%M")
    hhmm_e = datetime.fromtimestamp(end / 1000, timezone.utc).strftime("%H:%M")
    pretty = datetime.strptime(date, "%Y-%m-%d").strftime("%b %-d %Y")
    return {
        "id": f"{date}_{hhmm.replace(':','')}",
        "date": date,
        "start_ms": start, "end_ms": end,
        "label": f"{pretty} · {hhmm}–{hhmm_e}Z · {len(sensors)} sensor"
                 f"{'s' if len(sensors) != 1 else ''}" + (f" · {', '.join(dts)}" if dts else ""),
        "detections": dts,
        "sensors": sensors,                 # located, with detection windows
        "unlocated": sorted(unlocated),     # sensors in the pass with no known position
        "bbox": {"minlat": min(lats), "minlon": min(lons),
                 "maxlat": max(lats), "maxlon": max(lons)} if sensors else None,
        "center": {"lat": sum(lats) / len(lats), "lon": sum(lons) / len(lons)} if sensors else None,
    }


def load_flybys(force: bool = False) -> list[dict]:
    """All known flybys, newest first. A flyby with zero locatable sensors is
    skipped (it can't be shown on the map). Cached after first load."""
    global _cache
    if _cache is not None and not force:
        return _cache
    out: list[dict] = []
    if FLYBY_DIR.is_dir():
        for path in sorted(FLYBY_DIR.glob("*.csv")):
            date = _date_from_filename(path.name)
            rows = _parse_file(path)
            if date and rows:
                out.extend(_group(rows, date))
    skipped = [e for e in out if not e["sensors"]]
    if skipped:
        log.info("flyby: skipped %d pass(es) with no locatable sensor", len(skipped))
    _cache = [e for e in out if e["sensors"]]
    _cache.sort(key=lambda e: e["start_ms"], reverse=True)
    return _cache


def flyby_by_id(fid: str) -> dict | None:
    return next((e for e in load_flybys() if e["id"] == fid), None)


def flyby_csv(fid: str | None = None) -> str:
    """Ground-truth as CSV — one flyby (fid) or all. Columns match the source."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["FlybyId", "Date", "Sensor", "Lat", "Lon",
                "StartTimeUTC", "EndTimeUTC", "Detection"])
    events = [flyby_by_id(fid)] if fid else load_flybys()
    for e in (x for x in events if x):
        for s in e["sensors"]:
            for win in s["windows"]:
                w.writerow([
                    e["id"], e["date"], s["sensor"], s["lat"], s["lon"],
                    datetime.fromtimestamp(win["start_ms"] / 1000, timezone.utc).isoformat(),
                    datetime.fromtimestamp(win["end_ms"] / 1000, timezone.utc).isoformat(),
                    win["detection"],
                ])
    return out.getvalue()


# ── Uploaded detection file (compare overlay) ────────────────────────────────
_STATION_KEYS = ("station", "sensor", "device", "device_id", "site_sensor")
_TIME_KEYS = ("time", "timestamp", "detection_time", "detected_at", "start",
              "starttime", "start_time", "captured_ms", "time_ms", "epoch_ms")


def _coerce_time_ms(val) -> int | None:
    """Accept epoch ms/s, ISO-8601, or HH:MM:SS (needs a date, so unsupported alone)."""
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        return int(v if v > 1e11 else v * 1000)   # >~1e11 already ms
    s = str(val).strip()
    if s.replace(".", "", 1).isdigit():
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


def _pick(d: dict, keys) -> object:
    low = {(k or "").strip().lower(): v for k, v in d.items()}
    for k in keys:
        if k in low and low[k] not in (None, ""):
            return low[k]
    return None


def parse_detection_upload(raw: bytes, filename: str = "") -> dict:
    """Validate + normalize an uploaded detection file (CSV or JSON).

    Required per record: a station AND a detection time. Extra fields are ignored.
    Returns {ok, error?, warnings[], detections[{station,key,time_ms,lat?,lon?,located}],
    count, unlocated[], span}. `ok=False` with `error` when required fields are absent."""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    records: list[dict] = []
    is_json = filename.lower().endswith(".json") or text.lstrip()[:1] in "[{"
    try:
        if is_json:
            data = json.loads(text)
            if isinstance(data, dict):
                data = data.get("detections") or data.get("items") or data.get("data") or [data]
            records = [r for r in data if isinstance(r, dict)]
        else:
            records = list(csv.DictReader(io.StringIO(text)))
    except Exception as e:  # noqa: BLE001 — malformed file is user error, report it
        return {"ok": False, "error": f"could not parse {'JSON' if is_json else 'CSV'}: {e}",
                "warnings": [], "detections": [], "count": 0, "unlocated": [], "span": None}

    if not records:
        return {"ok": False, "error": "file has no records", "warnings": [],
                "detections": [], "count": 0, "unlocated": [], "span": None}

    # Field presence check on the first record (extra fields ignored).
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

    dets: list[dict] = []
    warnings: list[str] = []
    unlocated: set[str] = set()
    bad_time = bad_station = 0
    for r in records:
        st = _pick(r, _STATION_KEYS)
        tm = _coerce_time_ms(_pick(r, _TIME_KEYS))
        if not st:
            bad_station += 1
            continue
        if tm is None:
            bad_time += 1
            continue
        key = sensor_key(st)
        c = coord_for(st)
        if c is None:
            unlocated.add(key)
        dets.append({"station": str(st), "key": key, "time_ms": tm,
                     "lat": c["lat"] if c else None, "lon": c["lon"] if c else None,
                     "located": c is not None})
    if bad_station:
        warnings.append(f"{bad_station} row(s) had no station and were dropped")
    if bad_time:
        warnings.append(f"{bad_time} row(s) had an unparseable time and were dropped")
    if unlocated:
        warnings.append(f"{len(unlocated)} station(s) have no known position and won't map: "
                        + ", ".join(sorted(unlocated)))
    if not dets:
        return {"ok": False, "error": "no usable rows (every row missing station or time)",
                "warnings": warnings, "detections": [], "count": 0, "unlocated": [], "span": None}
    dets.sort(key=lambda d: d["time_ms"])
    return {"ok": True, "warnings": warnings, "detections": dets, "count": len(dets),
            "unlocated": sorted(unlocated),
            "span": {"start_ms": dets[0]["time_ms"], "end_ms": dets[-1]["time_ms"]}}
