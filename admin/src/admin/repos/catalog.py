"""Audio-coverage availability from the Cosmos ``audio_catalog`` — fast, no blob
walk. Ported from the review service so the Availability view lives behind the
admin's auth + site-RBAC.

The archiver upserts one small doc per hourly FLAC (partition ``/device_id``,
with ``written_at_ms`` + a stored ``tier``). Current tier is the stored field
(backfill set it; tier_sync keeps it current); we age-derive only as a fallback
when it's absent. Zero blob I/O, no Archive rehydration. Uses the admin's shared
managed identity (DefaultAzureCredential + the account-scoped Cosmos Data
Contributor role, same as the detections repo). Degrades to empty if the
container is missing/unreachable.
"""

from __future__ import annotations

import datetime
import logging
import time

log = logging.getLogger("admin.catalog")

# Tier ordered by how available it is. An hour that mixes tiers is reported as
# its COLDEST window: if any part of the hour needs rehydration, the hour is not
# fully online, and the grid must not imply otherwise.
_TIER_RANK = {"Hot": 0, "Cool": 1, "Cold": 2, "Archive": 3}

# A window is archived only after it closes, and the flush + upload + catalog
# upsert take a while after that. So the newest audio is ALWAYS at least one
# window plus this grace old, on a perfectly healthy sensor. It is the floor
# under both the "pending vs MISSING" call and the lag colour.
_FLUSH_GRACE_MIN = 15

# "This hour ended long ago" — the default for every cell that is not near now.
_LONG_PAST = 10 ** 6


def split_hour(hour: str) -> tuple[str, int] | None:
    """``"YYYY/MM/DD/HH"`` or ``"YYYY/MM/DD/HH-MMSS"`` -> ``("YYYY-MM-DD", HH)``.

    The archiver's window stem gained a ``-MMSS`` suffix when the OWA ring moved
    to 15-minute buckets (2026-08-07), so ``hour``/``hour_key`` stopped being a
    fixed-width hour key. Anything that treats them as one silently drops every
    sub-hour window — bucket through here instead. Windows are aligned to
    :00/:15/:30/:45 and never straddle an hour, so the stem's HH is the bucket.
    """
    parts = (hour or "").split("/")
    if len(parts) != 4:
        return None
    y, m, d, stem = parts
    if not stem[:2].isdigit():        # "-15" would int() to a negative hour
        return None
    hh = int(stem[:2])
    if not 0 <= hh <= 23:
        return None
    return f"{y}-{m}-{d}", hh


def split_window(hour: str) -> tuple[str, int, int] | None:
    """Like :func:`split_hour` but also returns the window's MINUTE offset within
    the hour: ``"2026/08/09/03-4500"`` -> ``("2026-08-09", 3, 45)``, and a legacy
    hourly ``"2026/08/09/03"`` -> ``("2026-08-09", 3, 0)``. Needed to say *which
    part* of an hour is present, not merely how much of it."""
    base = split_hour(hour)
    if base is None:
        return None
    stem = hour.split("/")[3]
    mm = 0
    if "-" in stem:
        tail = stem.split("-", 1)[1]
        if not tail[:2].isdigit():
            return None
        mm = int(tail[:2])
        if not 0 <= mm <= 59:
            return None
    return base[0], base[1], mm


# Tier -> (hue for the coverage bar, human label). An hour is painted as a
# left-to-right bar whose WIDTH is the fraction of the hour present and whose
# SEGMENTS are the per-tier split, so one cell carries both dimensions at once.
TIER_COLOR = {
    "Hot":     "#f9a825",
    "Cool":    "#4fa3d1",
    "Cold":    "#3b6ea8",
    "Archive": "#9aa0a6",
}
_EMPTY = "#161c23"


def _cell_css(windows: list[dict]) -> str:
    """A hard-stop linear-gradient that is a true 60-minute TIMELINE of the hour.

    Each window is drawn at its real position — a window at :30 starts at 50%
    across, not packed against the left edge — and the gaps between them stay the
    empty colour. That distinction matters once an hour holds 3 or 4 blocks:
    packing left would render ":00 + :45 present" identically to ":00 + :15
    present", which is a different outage. Emitted inline so no stylesheet rule
    can out-specify it.
    """
    stops, pos = [], 0.0
    for w in sorted(windows, key=lambda w: w["mm"]):
        start = 100.0 * w["mm"] / 60.0
        end = min(100.0, start + 100.0 * w["sec"] / 3600.0)
        if end <= pos:                       # fully overlapped by an earlier block
            continue
        start = max(start, pos)
        if start > pos:
            stops.append(f"{_EMPTY} {pos:.4g}% {start:.4g}%")
        color = TIER_COLOR.get(w["tier"], TIER_COLOR["Archive"])
        stops.append(f"{color} {start:.4g}% {end:.4g}%")
        pos = end
    if not stops:
        return _EMPTY
    if pos < 100.0:
        stops.append(f"{_EMPTY} {pos:.4g}% 100%")
    return f"linear-gradient(90deg,{','.join(stops)})"


def window_bounds(days: int, end: str, *, today: datetime.date | None = None
                  ) -> tuple[datetime.date, datetime.date, int, int]:
    """``(days, end)`` from the query string -> ``(start_d, end_d, lo_ms, hi_ms)``.

    The single definition of "the selected window". The grid and the sensor
    picker both filter on it, and if they each derived it the picker could offer
    a sensor whose grid then renders empty — or hide one whose grid has data.
    An unparseable ``end`` falls back to today rather than erroring, since it
    arrives from a URL a user can hand-edit.
    """
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    try:
        end_d = datetime.date.fromisoformat(end) if end else today
    except ValueError:
        end_d = today
    days = max(1, min(int(days or 30), 365))
    start_d = end_d - datetime.timedelta(days=days - 1)
    lo = int(datetime.datetime.combine(
        start_d, datetime.time.min, datetime.timezone.utc).timestamp() * 1000)
    hi = int(datetime.datetime.combine(
        end_d, datetime.time.max, datetime.timezone.utc).timestamp() * 1000)
    return start_d, end_d, lo, hi


def _dur(sec: int) -> str:
    """Compact age for the lag readout: ``45s`` / ``23m`` / ``2h 05m`` / ``3d 4h``."""
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m"
    if sec < 86400:
        return f"{sec // 3600}h {sec % 3600 // 60:02d}m"
    return f"{sec // 86400}d {sec % 86400 // 3600}h"


def _cell_tip(date: str, hh: int, cell: dict, elapsed_min: int = _LONG_PAST,
              grace_min: int = _FLUSH_GRACE_MIN) -> str:
    """Exactly what is available in this hour, and what is not: total, per-tier
    split, then one line per 15-minute slot with its size and tier.

    ``elapsed_min`` is minutes since this hour STARTED, measured against the real
    clock and deliberately allowed past 60 — the freshest slots of the hour that
    just ended are as provisional as the ones in the hour running now, and an
    hour boundary must not flip them to an outage. It splits an absent slot three
    ways instead of calling all of them MISSING:

    ``not yet``   the slot has not closed — there is nothing to archive yet.
    ``pending``   it closed within the last ``grace_min``, so the archiver may
                  still be flushing it. Not an outage, not yet proof of one.
    ``MISSING``   it closed, the grace passed, and no window landed.

    Without that split the hour in progress always renders as a fresh 75% gap,
    and an operator learns to discount the one column where a live stall would
    actually show up first.
    """
    sec = cell["sec"]
    in_progress = elapsed_min < 60
    lines = [f"{date} {hh:02d}:00–{(hh + 1) % 24:02d}:00 UTC"]
    split = " · ".join(f"{t} {s // 60}m" for t, s in sorted(cell["tiers"].items())
                       if s > 0)
    got = {w["mm"]: w for w in cell["windows"]}
    slots = sorted(got) if any(mm % 15 for mm in got) else [0, 15, 30, 45]
    if len(got) == 1 and 0 in got and got[0]["sec"] > 900:
        slots = [0]                                   # legacy whole-hour window
    slot_min = 60 if len(slots) == 1 else 15

    def _state(mm: int) -> str:
        """A slot can only hold audio once it has CLOSED, and only proves an
        outage once the flush grace after that has also passed."""
        if mm in got:
            return "archived"
        end = mm + slot_min
        if end > elapsed_min:
            return "not yet"
        if end + grace_min > elapsed_min:
            return "pending"
        return "MISSING"

    states = {mm: _state(mm) for mm in slots}
    n = {s: sum(1 for v in states.values() if v == s) for s in
         ("archived", "MISSING", "pending", "not yet")}

    if not in_progress:
        lines.append(f"Coverage: {sec // 60}m of 60m ({100 * sec / 3600:.0f}%)")
        lines.append(f"Windows present: {len(got)} of {len(slots)}")
    else:
        # No percentage for the hour in progress: any denominator is a guess
        # about windows that have not closed yet, and a number that drifts for
        # benign reasons is worse than no number. Count the states instead.
        lines.append(f"Coverage so far: {sec // 60}m — hour in progress")
        tally = [f"{n['archived']} archived"] + [
            f"{n[s]} {s}" for s in ("MISSING", "pending", "not yet") if n[s]]
        lines.append("Windows: " + " · ".join(tally))
    lines.append(f"Temperature: {split or '—'}")
    if "Archive" in cell["tiers"]:
        lines.append("  ⚠ Archive tier is offline — needs rehydration to read")
    for mm in slots:
        w = got.get(mm)
        end = mm + slot_min
        label = f"  {hh:02d}:{mm:02d}–{(hh + end // 60) % 24:02d}:{end % 60:02d}"
        if not w:
            lines.append(f"{label}  {states[mm]}")
            continue
        extra = ""
        if w["raw"] > w["sec"]:
            # `duration_s` exceeds the slot. Two distinct causes, and the wall
            # span tells them apart — report the observation, then the reading:
            #   content > elapsed  -> the same minutes are stored more than once
            #   span    > slot     -> the blob carries bursts from outside its slot
            # State both numbers so the diagnosis is checkable, not asserted.
            over = f"{w['raw'] // 60}m of audio in a {w['sec'] // 60}m slot"
            if w["span"] and w["raw"] > w["span"] + 60:
                extra = (f"  ⚠ {over}, wall span only {w['span'] // 60}m "
                         f"— content repeats (~{w['raw'] / max(1, w['span']):.1f}x)")
            elif w["span"] > w["slot"]:
                extra = (f"  ⚠ {over}, wall span {w['span'] // 60}m "
                         f"— carries bursts from outside this slot")
            else:
                extra = f"  ⚠ {over}"
        span = ""
        if w.get("first") and w.get("last"):
            span = f"  [{w['first']}→{w['last']}]"
        lines.append(f"{label}  {w['sec'] // 60}m  {w['tier']}  "
                     f"{w['bytes'] / 1e6:.1f} MB{span}{extra}")
    return "\n".join(lines)


class CatalogRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    @property
    def configured(self) -> bool:
        return bool(self._cfg.cosmos_endpoint)

    async def connect(self) -> None:
        if not self.configured:
            return
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.replay_catalog_container)
        log.info("audio catalog: %s/%s", self._cfg.cosmos_database, self._cfg.replay_catalog_container)

    def derive_tier(self, written_at_ms: int) -> str:
        if not written_at_ms:
            return "Hot"
        age_days = (time.time() * 1000 - written_at_ms) / 86_400_000
        if age_days < self._cfg.cool_after_days:
            return "Hot"
        if age_days < self._cfg.archive_after_days:
            return "Cool"
        return "Archive"

    async def coverage(self) -> dict:
        """Coverage grouped by tier, then device:
        ``{tier: {device_id: {hours, windows, bytes, first, last, site}}}``.
        Per-device ``site`` is kept raw so the caller can normalize + RBAC-filter.

        ``hours`` is real audio duration (``duration_s``), NOT a row count — one
        row stopped meaning one hour when 15-minute windows landed, and counting
        rows over-reports every OWA device 4x.
        """
        if self._container is None:
            return {}
        tiers: dict[str, dict] = {}
        query = ("SELECT c.device_id, c.site, c.hour, c.size_bytes, c.duration_s, "
                 "c.written_at_ms, c.tier FROM c")
        async for d in self._container.query_items(query=query):
            tier = d.get("tier") or self.derive_tier(int(d.get("written_at_ms") or 0))
            dev = d.get("device_id") or "?"
            hour = (d.get("hour") or "").replace("/", "-") + "Z"
            devs = tiers.setdefault(tier, {})
            dv = devs.setdefault(dev, {"hours": 0.0, "windows": 0, "bytes": 0,
                                       "first": hour, "last": hour,
                                       "site": d.get("site")})
            dv["hours"] += float(d.get("duration_s") or 0) / 3600.0
            dv["windows"] += 1
            dv["bytes"] += int(d.get("size_bytes") or 0)
            if hour:
                dv["first"] = min(dv["first"] or hour, hour)
                dv["last"] = max(dv["last"] or hour, hour)
        return tiers

    async def sensors(self, *, lo_ms: int = 0, hi_ms: int = 0) -> list[dict]:
        """``[{device_id, site}]`` for the Availability selector. DISTINCT is
        evaluated server-side so this stays cheap next to a full coverage scan.

        With ``lo_ms``/``hi_ms`` this returns only sensors holding at least one
        window inside that range — the picker then offers exactly the sensors
        whose grid would render something. The bound is on ``last_captured_ms``,
        the same field the grid queries, so the two cannot disagree.

        Deliberately an EXACT membership test rather than a cheaper overlap of
        each sensor's first/last stamp: a station that recorded either side of
        the window but nothing inside it is precisely the one worth hiding.
        """
        if self._container is None:
            return []
        out: list[dict] = []
        query = "SELECT DISTINCT c.device_id, c.site FROM c"
        params: list[dict] = []
        if lo_ms and hi_ms:
            query += " WHERE c.last_captured_ms >= @lo AND c.last_captured_ms <= @hi"
            params = [{"name": "@lo", "value": lo_ms}, {"name": "@hi", "value": hi_ms}]
        async for d in self._container.query_items(query=query, parameters=params or None):
            if d.get("device_id"):
                out.append({"device_id": d["device_id"], "site": d.get("site") or ""})
        out.sort(key=lambda x: x["device_id"])
        return out

    async def hourly_coverage(self, device_id: str, *, days: int = 30,
                              end: str = "") -> dict:
        """Per-hour archive coverage for ONE sensor over a UTC date window —
        the data behind the hourly grid.

        Returns ``{cells: {"YYYY-MM-DD": {hour: {sec, tier}}}, dates, covered_pct,
        total_sec, span_sec, latest_ms, site, first, last}`` plus the "now" block
        the grid needs to tell a gap apart from an hour that has not happened yet
        (``now_date``, ``now_hour``, ``now_pct``, ``lag_*``). Single-partition
        (partition key is ``device_id``), so this is a point read regardless of
        how large the catalog grows.
        """
        # One clock reading for the whole call: the grid, the span and the lag
        # must all agree on when "now" is, or a cell can be past in one and
        # future in another across a midnight/hour boundary.
        now = datetime.datetime.now(datetime.timezone.utc)
        empty = {"cells": {}, "dates": [], "covered_pct": 0.0, "total_sec": 0,
                 "span_sec": 0, "latest_ms": 0, "site": "", "first": "", "last": "",
                 "now_date": now.date().isoformat(), "now_hour": now.hour,
                 "now_pct": round(100.0 * now.minute / 60.0, 2),
                 "now_utc": now.strftime("%Y-%m-%d %H:%M"),
                 "latest_utc": "", "lag_sec": 0, "lag_state": "none",
                 "lag_ok_sec": 0, "lag_text": "", "window_min": 60}
        if self._container is None or not device_id:
            return empty
        start_d, end_d, lo, hi = window_bounds(days, end, today=now.date())

        cells: dict[str, dict[int, dict]] = {}
        latest_ms = 0
        site = ""
        first = last = ""
        # Reads EVERY metadata generation: legacy hourly (`HH`), 15-min flat
        # (`HH-MMSS`), and schema-v2 (`.revisions/<sha>`). All three carry these
        # fields 100%. NOTE `burst_count` is only ~43% populated on legacy docs,
        # which is why coverage is computed from `duration_s` and never bursts.
        query = ("SELECT c.hour, c.duration_s, c.tier, c.written_at_ms, c.site, "
                 "c.size_bytes, c.first_captured_ms, c.last_captured_ms "
                 "FROM c WHERE c.device_id=@d "
                 "AND c.last_captured_ms >= @lo AND c.last_captured_ms <= @hi")
        params = [{"name": "@d", "value": device_id},
                  {"name": "@lo", "value": lo}, {"name": "@hi", "value": hi}]
        async for d in self._container.query_items(
                query=query, parameters=params, partition_key=device_id):
            bucket = split_window(d.get("hour") or "")
            if not bucket:
                continue
            date, hh, mm = bucket
            raw = int(float(d.get("duration_s") or 0))
            # A window contributes at most its own slot. `duration_s` can EXCEED
            # the slot (re-flush merges re-bucketed bursts into an existing blob —
            # seen at 2685s inside a 900s window), and uncapped that renders an
            # hour as >100% covered. The surplus audio belongs to other hours.
            slot = 900 if "-" in d["hour"].split("/")[3] else 3600
            sec = min(raw, slot)
            tier = d.get("tier") or self.derive_tier(int(d.get("written_at_ms") or 0))
            cell = cells.setdefault(date, {}).setdefault(
                hh, {"sec": 0, "tier": tier, "tiers": {}, "windows": []})
            cell["sec"] += sec
            cell["tiers"][tier] = cell["tiers"].get(tier, 0) + sec
            # The observed capture range. There is NO explicit end field, and
            # last_captured_ms means different things per generation: on 15-min
            # windows it is the LAST BURST'S START (03:14:55 for a window ending
            # 03:15:00), on legacy hourly rows it is the window END (11:00:00).
            # Show the raw values rather than deriving a false end.
            def _hms(ms):
                return (datetime.datetime.fromtimestamp(
                    ms / 1000, datetime.timezone.utc).strftime("%H:%M:%S") if ms else "")
            f_ms, l_ms = d.get("first_captured_ms"), d.get("last_captured_ms")
            span = int((l_ms - f_ms) / 1000) if (f_ms and l_ms) else 0
            cell["windows"].append({"mm": mm, "sec": sec, "raw": raw, "tier": tier,
                                    "bytes": int(d.get("size_bytes") or 0),
                                    "slot": slot, "span": span,
                                    "first": _hms(f_ms), "last": _hms(l_ms)})
            if _TIER_RANK.get(tier, 9) > _TIER_RANK.get(cell["tier"], 9):
                cell["tier"] = tier            # coldest window wins
            latest_ms = max(latest_ms, int(d.get("last_captured_ms") or 0))
            site = site or (d.get("site") or "")
            stamp = (d.get("hour") or "").replace("/", "-")
            if stamp:
                first = min(first or stamp, stamp)
                last = max(last or stamp, stamp)

        now_date, now_hour = now.date().isoformat(), now.hour
        dates = [(end_d - datetime.timedelta(days=i)).isoformat() for i in range(days)]
        in_grid = set(dates)

        total_sec = 0
        for date, hours in cells.items():
            for cell in hours.values():
                cell["sec"] = min(cell["sec"], 3600)      # an hour holds 60 min
                cell["windows"].sort(key=lambda w: w["mm"])
                # Only what the grid actually draws counts toward its percentage.
                # The query filters on `last_captured_ms`, but cells bucket on the
                # `hour` STEM, so a legacy 23:00 window whose stamped end is
                # midnight lands on the day before the range and would otherwise
                # inflate the total against a span that never included it.
                if date in in_grid:
                    total_sec += cell["sec"]
                cell["css"] = _cell_css(cell["windows"])

        def _since_hour_start(date: str, hh: int) -> int:
            """Minutes from the top of that hour to now — negative for an hour
            still ahead of the clock, past 60 for one already over."""
            start = datetime.datetime.combine(
                datetime.date.fromisoformat(date), datetime.time(hh),
                datetime.timezone.utc)
            return int((now - start).total_seconds() // 60)

        for date, hours in cells.items():
            for hh, cell in hours.items():
                cell["tip"] = _cell_tip(date, hh, cell, _since_hour_start(date, hh))
        # The span must stop at NOW, not at the end of today. Counting the rest of
        # today as uncovered silently docks every sensor's percentage by up to a
        # full day and makes a healthy sensor look like it is losing audio.
        span_end = min(datetime.datetime.combine(
            end_d, datetime.time.max, datetime.timezone.utc), now)
        span_start = datetime.datetime.combine(
            start_d, datetime.time.min, datetime.timezone.utc)
        span_sec = max(0, int((span_end - span_start).total_seconds()))
        tier_totals: dict[str, int] = {}
        for hours in cells.values():
            for cell in hours.values():
                for t, s in cell["tiers"].items():
                    tier_totals[t] = tier_totals.get(t, 0) + s

        # How far behind live the archive is for this sensor. `latest_ms` is the
        # newest burst START we have archived, and a window only lands after it
        # closes and flushes, so a HEALTHY sensor still sits one window plus flush
        # latency behind — see `lag_ok_sec`. Only meaningful when the grid runs up
        # to now; an older `end` date makes it a property of the range, not health.
        newest_slot = 3600
        for hours in cells.values():
            for cell in hours.values():
                for w in cell["windows"]:
                    newest_slot = min(newest_slot, w["slot"])
        lag_ok_sec = newest_slot + _FLUSH_GRACE_MIN * 60
        lag_live = end_d >= now.date()
        lag_sec = max(0, int(now.timestamp() - latest_ms / 1000)) if latest_ms else 0
        lag_state = "none"
        if lag_live and latest_ms:
            lag_state = ("ok" if lag_sec <= lag_ok_sec
                         else "warn" if lag_sec <= 2 * lag_ok_sec else "bad")

        return {"cells": cells, "dates": dates, "total_sec": total_sec,
                "span_sec": span_sec, "tier_totals": tier_totals,
                "covered_pct": round(100.0 * total_sec / span_sec, 1) if span_sec else 0.0,
                "latest_ms": latest_ms, "site": site, "first": first, "last": last,
                "start": start_d.isoformat(), "end": end_d.isoformat(),
                "now_date": now_date, "now_hour": now_hour,
                "now_pct": round(100.0 * now.minute / 60.0, 2),
                "now_utc": now.strftime("%Y-%m-%d %H:%M"),
                "latest_utc": (datetime.datetime.fromtimestamp(
                    latest_ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                    if latest_ms else ""),
                "lag_sec": lag_sec, "lag_state": lag_state,
                "lag_ok_sec": lag_ok_sec, "lag_text": _dur(lag_sec),
                "window_min": newest_slot // 60}

    async def windows_for_hours(self, device_id: str,
                                hours: list[str]) -> list[dict]:
        """The archived windows inside a set of selected grid hours, for export.

        ``hours`` are ``"YYYY-MM-DDTHH"`` — exactly the cells the Availability grid
        drew. Queried as ONE range (min..max) and then filtered to the selected
        set, because a scattered selection would otherwise be one Cosmos query per
        hour; the range is bounded by the grid, so the over-read is small.

        Returns one row per stored window — NOT per hour. A 15-minute-window
        device contributes up to four rows per hour, and each is its own file: the
        archive's own boundaries are the honest unit here, since concatenating
        across them would invent continuity over gaps that may be real outages.
        """
        if self._container is None or not device_id or not hours:
            return []
        want = set(hours)
        stamps = []
        for h in want:
            try:
                d, hh = h.split("T")
                stamps.append(datetime.datetime.combine(
                    datetime.date.fromisoformat(d), datetime.time(int(hh)),
                    datetime.timezone.utc))
            except (ValueError, TypeError):
                continue
        if not stamps:
            return []
        lo = int(min(stamps).timestamp() * 1000)
        # +1 h so the last selected hour is fully covered; last_captured_ms is a
        # burst START on 15-min windows, so an inclusive bound would clip it.
        hi = int((max(stamps) + datetime.timedelta(hours=1)).timestamp() * 1000)
        query = ("SELECT c.hour, c.blob_path, c.size_bytes, c.duration_s, c.tier, "
                 "c.sample_rate, c.first_captured_ms, c.last_captured_ms, c.site "
                 "FROM c WHERE c.device_id=@d "
                 "AND c.last_captured_ms >= @lo AND c.last_captured_ms <= @hi")
        params = [{"name": "@d", "value": device_id},
                  {"name": "@lo", "value": lo}, {"name": "@hi", "value": hi}]
        out: list[dict] = []
        async for d in self._container.query_items(
                query=query, parameters=params, partition_key=device_id):
            bucket = split_window(d.get("hour") or "")
            if not bucket or not d.get("blob_path"):
                continue
            date, hh, mm = bucket
            if f"{date}T{hh:02d}" not in want:
                continue
            sr = int(d.get("sample_rate") or 0)
            dur = int(float(d.get("duration_s") or 0))
            out.append({
                "hour": d["hour"], "cell": f"{date}T{hh:02d}", "mm": mm,
                "blob_path": d["blob_path"], "tier": d.get("tier") or "Hot",
                "size_bytes": int(d.get("size_bytes") or 0),
                "duration_s": dur, "sample_rate": sr, "site": d.get("site") or "",
                # 16-bit mono PCM is what the FLAC decodes to, so the WAV size is
                # exactly this plus a 44-byte header. Shown BEFORE download because
                # an hour of 16 kHz audio is ~115 MB and a day is ~2.7 GB.
                "wav_bytes": dur * sr * 2 + 44 if (dur and sr) else 0,
            })
        out.sort(key=lambda w: (w["cell"], w["mm"]))
        return out

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()
        self._client = self._credential = self._container = None


async def live_coverage(cfg) -> dict:
    """The 'Live' availability stage: audio buffered in Redis right now —
    memory-only, MAXLEN-bounded, not yet archived to Blob. Scans the tail of the
    live stream (most-recent ``live_scan`` bursts) PLUS the edge-detection
    segments ring (Stillhouse event audio, which bypasses the cascade and would
    otherwise be invisible here until the hourly archive), groups by device.
    Returns ``{devices: {dev: {hours, bytes, first, last, site}}}`` shaped like
    the catalog tiers — here ``hours`` is the buffered-burst count. Binary read
    (``decode_responses=False``) because burst entries carry raw FLAC bytes.
    """
    import datetime
    import redis.asyncio as aioredis

    client = aioredis.from_url(cfg.redis_url, decode_responses=False)
    try:
        await client.ping()
        devices: dict[str, dict] = {}
        # Scan EVERY live burst ring, not just the quad stream: the OWA/OCONUS ring
        # and the hold ring split off from audio_bursts, so scanning only
        # cfg.live_stream drops every overseas/no-position device from Live.
        streams = [cfg.live_stream]
        for extra in (getattr(cfg, "live_owa_stream", ""),
                      getattr(cfg, "live_hold_stream", ""),
                      getattr(cfg, "live_segments_stream", "")):
            extra = (extra or "").strip()
            if extra and extra not in streams:
                streams.append(extra)
        for stream in streams:
            try:
                entries = await client.xrevrange(stream, count=cfg.live_scan)
            except Exception:  # segments ring may not exist yet — bursts still shown
                continue
            for _id, f in entries:
                audio = f.get(b"audio")
                if not audio:
                    continue
                dev = (f.get(b"device_id") or b"").decode("utf-8", "ignore") or "?"
                cap = int(f.get(b"captured_ms", b"0") or 0)
                site = (f.get(b"site") or b"").decode("utf-8", "ignore")
                dv = devices.setdefault(dev, {"hours": 0, "bytes": 0, "site": site,
                                              "_first": cap, "_last": cap})
                dv["hours"] += 1
                dv["bytes"] += len(audio)
                if cap:
                    dv["_first"] = min(dv["_first"] or cap, cap)
                    dv["_last"] = max(dv["_last"], cap)

        def _iso(ms):
            return (datetime.datetime.utcfromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%SZ")
                    if ms else "—")

        for dv in devices.values():
            dv["first"] = _iso(dv.pop("_first"))
            dv["last"] = _iso(dv.pop("_last"))
        return {"devices": devices}
    finally:
        await client.aclose()
