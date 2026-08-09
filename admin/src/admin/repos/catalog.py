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


def _cell_tip(date: str, hh: int, cell: dict) -> str:
    """Exactly what is available in this hour, and what is not: total, per-tier
    split, then one line per 15-minute slot with its size and tier (or MISSING)."""
    sec = cell["sec"]
    lines = [f"{date} {hh:02d}:00–{(hh + 1) % 24:02d}:00 UTC",
             f"Coverage: {sec // 60}m of 60m ({100 * sec / 3600:.0f}%)"]
    split = " · ".join(f"{t} {s // 60}m" for t, s in sorted(cell["tiers"].items())
                       if s > 0)
    lines.append(f"Tier: {split or '—'}")
    got = {w["mm"]: w for w in cell["windows"]}
    slots = sorted(got) if any(mm % 15 for mm in got) else [0, 15, 30, 45]
    if len(got) == 1 and 0 in got and got[0]["sec"] > 900:
        slots = [0]                                   # legacy whole-hour window
    lines.append(f"Windows present: {len(got)} of {len(slots)}")
    for mm in slots:
        w = got.get(mm)
        end = mm + (60 if len(slots) == 1 else 15)
        label = f"  {hh:02d}:{mm:02d}–{(hh + end // 60) % 24:02d}:{end % 60:02d}"
        if not w:
            lines.append(f"{label}  MISSING")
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

    async def sensors(self) -> list[dict]:
        """``[{device_id, site}]`` for the Availability selector. DISTINCT is
        evaluated server-side so this stays cheap next to a full coverage scan."""
        if self._container is None:
            return []
        out: list[dict] = []
        query = "SELECT DISTINCT c.device_id, c.site FROM c"
        async for d in self._container.query_items(query=query):
            if d.get("device_id"):
                out.append({"device_id": d["device_id"], "site": d.get("site") or ""})
        out.sort(key=lambda x: x["device_id"])
        return out

    async def hourly_coverage(self, device_id: str, *, days: int = 30,
                              end: str = "") -> dict:
        """Per-hour archive coverage for ONE sensor over a UTC date window —
        the data behind the hourly grid.

        Returns ``{cells: {"YYYY-MM-DD": {hour: {sec, tier}}}, dates, covered_pct,
        total_sec, span_sec, latest_ms, site, first, last}``. Single-partition
        (partition key is ``device_id``), so this is a point read regardless of
        how large the catalog grows.
        """
        empty = {"cells": {}, "dates": [], "covered_pct": 0.0, "total_sec": 0,
                 "span_sec": 0, "latest_ms": 0, "site": "", "first": "", "last": ""}
        if self._container is None or not device_id:
            return empty
        try:
            end_d = (datetime.date.fromisoformat(end) if end
                     else datetime.datetime.now(datetime.timezone.utc).date())
        except ValueError:
            end_d = datetime.datetime.now(datetime.timezone.utc).date()
        days = max(1, min(int(days or 30), 365))
        start_d = end_d - datetime.timedelta(days=days - 1)
        lo = int(datetime.datetime.combine(
            start_d, datetime.time.min, datetime.timezone.utc).timestamp() * 1000)
        hi = int(datetime.datetime.combine(
            end_d, datetime.time.max, datetime.timezone.utc).timestamp() * 1000)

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

        total_sec = 0
        for hours in cells.values():
            for cell in hours.values():
                cell["sec"] = min(cell["sec"], 3600)      # an hour holds 60 min
                cell["windows"].sort(key=lambda w: w["mm"])
                total_sec += cell["sec"]
                cell["css"] = _cell_css(cell["windows"])
        for date, hours in cells.items():
            for hh, cell in hours.items():
                cell["tip"] = _cell_tip(date, hh, cell)
        dates = [(end_d - datetime.timedelta(days=i)).isoformat() for i in range(days)]
        span_sec = days * 86400
        tier_totals: dict[str, int] = {}
        for hours in cells.values():
            for cell in hours.values():
                for t, s in cell["tiers"].items():
                    tier_totals[t] = tier_totals.get(t, 0) + s
        return {"cells": cells, "dates": dates, "total_sec": total_sec,
                "span_sec": span_sec, "tier_totals": tier_totals,
                "covered_pct": round(100.0 * total_sec / span_sec, 1) if span_sec else 0.0,
                "latest_ms": latest_ms, "site": site, "first": first, "last": last,
                "start": start_d.isoformat(), "end": end_d.isoformat()}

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
