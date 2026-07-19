"""SoH history — per-device time series from Cosmos `soh_history`.

Ingest writes one doc per verified /v1/soh heartbeat (payload as-is, camelCase
phone fields, 90-day container TTL). This repo runs the single-partition range
query for one device and maps docs to the admin's snake_case fields (the same
mapping SensorsRepo.read_soh applies to the latest-value Redis hash), oldest
first so charts can plot without re-sorting. Azure SDKs imported lazily; not
configured / any error => [] (the Sensors page just shows no history).
"""

from __future__ import annotations

import logging
import time

from .sensors import _power_state   # shared raw-doc → power-state derivation

log = logging.getLogger("admin.soh_history")

# Android PowerManager thermal status. Phones report the NAME (e.g. "critical"),
# not the int; shutdown(6) clamps to emergency(5). None when absent (no thermal data).
_TS_INT = {"none": 0, "light": 1, "moderate": 2, "severe": 3,
           "critical": 4, "emergency": 5, "shutdown": 5}


def _ts_int(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return max(0, min(5, int(v)))
    if isinstance(v, str):
        return _TS_INT.get(v.strip().lower())
    return None


def _map(d: dict) -> dict:
    bp = d.get("batteryPercent")
    temp_dc = d.get("batteryTemperatureDeciC")
    return {
        "at_ms": d.get("captured_ms") or (d.get("_ts", 0) * 1000),
        "battery_percent": bp if isinstance(bp, (int, float)) and bp >= 0 else None,
        "battery_temp_c": (temp_dc / 10.0) if isinstance(temp_dc, (int, float)) else None,
        "charging": bool(d.get("charging")),
        # Charging / plugged-idle / heat-cut / on-battery — derived from the raw
        # heartbeat (batteryPlugged + activelyCharging + health/temp). Older
        # heartbeats lack the new fields → falls back to the `charging` bool.
        "power_state": _power_state(d),
        "cell_rssi_dbm": d.get("cellularRssiDbm"),
        "wifi_rssi_dbm": d.get("wifiRssiDbm"),
        "network_type": (d.get("networkType") or "").lower(),
        "cpu_usage_pct": d.get("cpuUsagePercent"),
        "cpu_temp_c": d.get("cpuTempC"),
        "gpu_temp_c": d.get("gpuTempC"),
        # Screen on/off — drawn as a top ribbon on the SoH history. NOTE: the phone
        # (Gauger) must send `screenOn` in the SoH payload; absent today, so this is
        # None until the phone app adds it, and the ribbon renders nothing.
        "screen_on": (bool(d["screenOn"]) if d.get("screenOn") is not None else None),
        # Rich monitor (Gauger) trends: thermal headroom (0..1+, throttling ≥1) and
        # battery current in mA (signed — negative = draining under load). Absent on
        # devices/builds that don't report them → None (chart just omits the series).
        "thermal_headroom": d.get("thermalHeadroom"),
        "thermal_state": _ts_int(d.get("thermalState")),
        "battery_current_ma": (d["batteryCurrentNowUa"] / 1000.0)
            if isinstance(d.get("batteryCurrentNowUa"), (int, float)) else None,
    }


class SohHistoryRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    @property
    def configured(self) -> bool:
        return self._container is not None

    async def connect(self) -> None:
        if not self._cfg.cosmos_endpoint or not self._cfg.cosmos_soh_history_container:
            log.info("soh history disabled (no cosmos endpoint/container)")
            return
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.cosmos_soh_history_container)
        log.info("soh history from cosmos %s/%s",
                 self._cfg.cosmos_database, self._cfg.cosmos_soh_history_container)

    # History is kept forever (container TTL -1). To render ANY span without
    # dumping millions of raw points at a chart, the read is adaptive: raw points
    # for short windows (full detail), server-side time-bucketed averages for long
    # ones (bounded count). "Nice" bucket sizes so bucket edges land on clean
    # boundaries: 1m,5m,15m,1h,6h,1d,1w.
    _RAW_CAP = 3000       # return raw if the window holds <= this many docs
    _TARGET_BUCKETS = 1500
    _BUCKETS_MS = [60_000, 300_000, 900_000, 3_600_000,
                   21_600_000, 86_400_000, 604_800_000]

    async def _count(self, device_id: str, cutoff_ms: int) -> int:
        q = "SELECT VALUE COUNT(1) FROM c WHERE c.device_id=@dev AND c.captured_ms>=@c"
        p = [{"name": "@dev", "value": device_id}, {"name": "@c", "value": cutoff_ms}]
        async for n in self._container.query_items(query=q, parameters=p, partition_key=device_id):
            return int(n)
        return 0

    async def _oldest(self, device_id: str, cutoff_ms: int) -> int:
        """Oldest captured_ms at/after cutoff (0 if none) — sizes buckets by the
        real data span rather than the nominal window."""
        q = "SELECT VALUE MIN(c.captured_ms) FROM c WHERE c.device_id=@dev AND c.captured_ms>=@c"
        p = [{"name": "@dev", "value": device_id}, {"name": "@c", "value": cutoff_ms}]
        async for m in self._container.query_items(query=q, parameters=p, partition_key=device_id):
            return int(m) if isinstance(m, (int, float)) else 0
        return 0

    async def history(self, device_id: str, hours: float = 24.0) -> list[dict]:
        """One device's SoH over the window, oldest first (chart-ready). Raw for
        short spans; downsampled to time-bucket averages for long spans."""
        if self._container is None or not device_id:
            return []
        now_ms = int(time.time() * 1000)
        window_ms = int(hours * 3600 * 1000)
        cutoff_ms = now_ms - window_ms
        try:
            n = await self._count(device_id, cutoff_ms)
            if n == 0:
                return []
            if n <= self._RAW_CAP:
                return await self._raw(device_id, cutoff_ms)
            # Size buckets from the ACTUAL data span (oldest in-window → now), NOT
            # the nominal window. "All" is a 10-year window, so sizing by the window
            # picks 1-week buckets and collapses a few days of data into ~1 point.
            # Sizing by the real span makes "All" show everything held at the finest
            # bucket that fits, and auto-coarsens as history grows.
            oldest_ms = await self._oldest(device_id, cutoff_ms)
            span_ms = min(window_ms, now_ms - oldest_ms) if oldest_ms else window_ms
            return await self._bucketed(device_id, cutoff_ms, max(1, span_ms))
        except Exception as e:  # noqa: BLE001 — history is best-effort
            log.warning("soh history query failed for %s: %s", device_id, e)
            return []

    async def _raw(self, device_id: str, cutoff_ms: int) -> list[dict]:
        q = ("SELECT * FROM c WHERE c.device_id=@dev AND c.captured_ms>=@c "
             "ORDER BY c.captured_ms ASC OFFSET 0 LIMIT @lim")
        p = [{"name": "@dev", "value": device_id}, {"name": "@c", "value": cutoff_ms},
             {"name": "@lim", "value": self._RAW_CAP}]
        out = []
        async for item in self._container.query_items(query=q, parameters=p, partition_key=device_id):
            out.append(_map(item))
        return out

    async def _bucketed(self, device_id: str, cutoff_ms: int, window_ms: int) -> list[dict]:
        """Server-side downsample: one point per time bucket (bucket sized so the
        window yields <= _TARGET_BUCKETS points). Cosmos GROUP BY runs in-partition."""
        bucket = next((b for b in self._BUCKETS_MS if window_ms / b <= self._TARGET_BUCKETS),
                      self._BUCKETS_MS[-1])
        q = ("SELECT MAX(c.captured_ms) AS at_ms, "
             "AVG(c.batteryPercent) AS batt, AVG(c.batteryTemperatureDeciC) AS temp_dc, "
             "AVG(c.charging ? 1 : 0) AS chg, "
             # Power-state fractions (new fields; absent in old docs → 0):
             "AVG((IS_DEFINED(c.batteryPlugged) AND c.batteryPlugged != 0) ? 1 : 0) AS plugged, "
             "AVG(c.activelyCharging ? 1 : 0) AS active, "
             "AVG(c.batteryHealth = 3 ? 1 : 0) AS hot, "
             "AVG(c.wifiRssiDbm) AS wifi, AVG(c.cellularRssiDbm) AS cell, "
             "AVG(c.cpuUsagePercent) AS cpu_usage, AVG(c.cpuTempC) AS cpu_temp, "
             "AVG(c.gpuTempC) AS gpu_temp, "
             "AVG((IS_DEFINED(c.screenOn) AND c.screenOn) ? 1 : 0) AS screen_frac, "
             "SUM(IS_DEFINED(c.screenOn) ? 1 : 0) AS screen_n, "
             "AVG(c.thermalHeadroom) AS headroom, AVG(c.batteryCurrentNowUa) AS curr_ua, "
             # Worst thermal state seen in the bucket (names -> int); ts_n counts rows
             # that reported one, so a bucket of pre-bench rows stays null (gray band).
             "MAX(c.thermalState='emergency' OR c.thermalState='shutdown' ? 5 : "
             "(c.thermalState='critical' ? 4 : (c.thermalState='severe' ? 3 : "
             "(c.thermalState='moderate' ? 2 : (c.thermalState='light' ? 1 : 0))))) AS ts_max, "
             "SUM(IS_DEFINED(c.thermalState) ? 1 : 0) AS ts_n "
             "FROM c WHERE c.device_id=@dev AND c.captured_ms>=@c "
             "GROUP BY FLOOR(c.captured_ms/@b)")
        p = [{"name": "@dev", "value": device_id}, {"name": "@c", "value": cutoff_ms},
             {"name": "@b", "value": bucket}]
        rows = []
        async for r in self._container.query_items(query=q, parameters=p, partition_key=device_id):
            bp, temp_dc = r.get("batt"), r.get("temp_dc")

            # Bucket power state = majority behaviour over the bucket. Prefer the
            # new fields; fall back to the legacy `charging` bool for old data
            # (which can't separate charging from a plugged-idle hold).
            def _frac(x):
                return x if isinstance(x, (int, float)) else 0.0
            chg = r.get("chg")
            if _frac(r.get("active")) >= 0.5:
                power_state = "charging"
            elif _frac(r.get("plugged")) >= 0.5:
                hot = (_frac(r.get("hot")) >= 0.5
                       or (isinstance(temp_dc, (int, float)) and temp_dc >= 450))
                power_state = "plugged_hot" if hot else "plugged_idle"
            elif isinstance(chg, (int, float)) and chg >= 0.5:
                power_state = "charging"   # legacy: on external power, undivisible
            else:
                power_state = "battery"

            rows.append({
                "at_ms": int(r.get("at_ms") or 0),
                "battery_percent": round(bp) if isinstance(bp, (int, float)) else None,
                "battery_temp_c": round(temp_dc / 10.0, 1) if isinstance(temp_dc, (int, float)) else None,
                # bucket "charge state" = was the device charging for the
                # MAJORITY of the bucket (fraction of charging heartbeats)
                "charging": isinstance(r.get("chg"), (int, float)) and r["chg"] >= 0.5,
                "power_state": power_state,
                "wifi_rssi_dbm": round(r["wifi"]) if isinstance(r.get("wifi"), (int, float)) else None,
                "cell_rssi_dbm": round(r["cell"]) if isinstance(r.get("cell"), (int, float)) else None,
                "network_type": "",
                "cpu_usage_pct": round(r["cpu_usage"], 1) if isinstance(r.get("cpu_usage"), (int, float)) else None,
                "cpu_temp_c": round(r["cpu_temp"], 1) if isinstance(r.get("cpu_temp"), (int, float)) else None,
                "gpu_temp_c": round(r["gpu_temp"], 1) if isinstance(r.get("gpu_temp"), (int, float)) else None,
                # bucket screen state = on for the MAJORITY of the bucket; None when
                # the phone never reported screenOn in the bucket (so the ribbon stays
                # hidden for non-Gauger phones instead of drawing a false "off" track).
                "screen_on": ((r.get("screen_frac") or 0) >= 0.5) if (r.get("screen_n") or 0) > 0 else None,
                "thermal_headroom": round(r["headroom"], 3) if isinstance(r.get("headroom"), (int, float)) else None,
                "thermal_state": (int(r["ts_max"]) if isinstance(r.get("ts_max"), (int, float))
                                  and (r.get("ts_n") or 0) > 0 else None),
                "battery_current_ma": round(r["curr_ua"] / 1000.0) if isinstance(r.get("curr_ua"), (int, float)) else None,
                "bucketed": True,
            })
        rows.sort(key=lambda x: x["at_ms"])  # GROUP BY is unordered
        return rows

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()
        self._client = self._container = self._credential = None
