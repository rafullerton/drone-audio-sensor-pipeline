"""Sensor liveness from AUDIO DELIVERY, not detections.

The AST voice gate stamps a per-device heartbeat in Redis on every burst it
sees (clean OR voice-wiped), so this reflects "is the sensor actually delivering
audio" independent of whether anything was detected or the audio was voice-
removed. Reads the two hashes the gate maintains:
  sensors:audio        device_id -> {"last_ms","site","origin","sample_rate"}
  sensors:audio_count  device_id -> total bursts delivered
"""

from __future__ import annotations

import json
import logging

from ..site import canonical_sensor_id, classify_routing, normalize_site
import time

log = logging.getLogger("admin.sensors")

# Only seed a "provisioned, awaiting first SoH" row for a slot approved within
# this window. device_slots holds EVERY ever-approved device (incl. retired/sim
# units whose SoH will never come), so without a recency bound the sensors page
# fills with dead slots. Fresh approvals show <1 h old; retired slots are days+.
PROVISIONED_SEED_MAX_AGE_S = 24 * 3600


def _online(last_ms: int, warn_s: int, off_s: int) -> str:
    if not last_ms:
        return "offline"
    age = (time.time() * 1000 - last_ms) / 1000
    if age <= warn_s:
        return "online"
    if age <= off_s:
        return "stale"
    return "offline"


def audio_ages(raw: str | bytes | None, now: float) -> tuple[int | None, int | None]:
    """One `sensors:audio` value -> ``(delivery_age_s, capture_age_s)``.

    The hash carries two different clocks and they answer different questions:

    ``recv_ms``  when the burst REACHED us — "is this sensor delivering?"
    ``last_ms``  when the audio was CAPTURED — "how current is what it sends?"

    A batch/pull feed (gov blob, Shaw) delivers every few seconds while its
    capture time trails by hours, so liveness must be judged on ``recv_ms``.
    Judging it on ``last_ms`` reported actively-delivering gov stations as dark
    — which is exactly how the SOH page and the Sensors page came to disagree
    about the same hash. Both ages are returned so a caller can show the lag
    without folding it into the verdict. ``last_ms`` remains the delivery
    fallback for heartbeats written before ``recv_ms`` existed.

    Returns ``(None, None)`` for a missing, unparseable, or timestamp-less
    heartbeat — "unknown", which is not the same as "dark".
    """
    if not raw:
        return None, None
    try:
        m = json.loads(raw)
        cap_ms = int(m.get("last_ms") or 0) or None
        recv_ms = int(m.get("recv_ms") or 0) or cap_ms
    except Exception:  # noqa: BLE001 — a corrupt heartbeat is unknown, never dark
        return None, None
    return (int(now - recv_ms / 1000) if recv_ms else None,
            int(now - cap_ms / 1000) if cap_ms else None)


class SensorsRepo:
    """Audio-delivery liveness, read from the AST gate's Redis heartbeats."""

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._r = None
        # Optional device_slots catalog (approved-device seeding). None => off.
        self._slots = None
        self._prov_cache: list[dict] | None = None
        self._prov_at = 0.0

    async def connect(self) -> None:
        import redis.asyncio as aioredis

        self._r = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
        await self._r.ping()
        log.info("sensors liveness from audio heartbeats (%s)", self._cfg.heartbeat_hash)
        # Approved-device catalog (device_slots, written at admin approval). Lets a
        # just-provisioned edge unit appear on the Sensors/SOH pages BEFORE its
        # first signed SoH heartbeat. Guarded: if Cosmos isn't configured or the
        # client can't be built, we silently keep the Redis-only view.
        if getattr(self._cfg, "cosmos_endpoint", ""):
            try:
                from azure.cosmos.aio import CosmosClient
                from azure.identity.aio import DefaultAzureCredential

                self._slots_cred = DefaultAzureCredential()
                self._slots_client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._slots_cred)
                self._slots = (self._slots_client
                               .get_database_client(self._cfg.cosmos_database)
                               .get_container_client(self._cfg.cosmos_slots_container))
                log.info("provisioned-device seeding from %s/%s", self._cfg.cosmos_database,
                         self._cfg.cosmos_slots_container)
            except Exception as e:  # noqa: BLE001 — degrade to redis-only
                log.warning("device_slots catalog unavailable (provisioned seeding off): %s", e)
                self._slots = None

    async def _provisioned_devices(self) -> list[dict]:
        """Approved devices from the device_slots catalog (active_kid set at admin
        approval): [{device_id, site}]. Cached ~30 s in-process; any failure yields
        the last cache (or []) so the sensors page never breaks on a catalog hiccup."""
        if self._slots is None:
            return []
        now = time.time()
        if self._prov_cache is not None and (now - self._prov_at) < 30:
            return self._prov_cache
        out: list[dict] = []
        try:
            async for d in self._slots.read_all_items():
                did = d.get("device_id")
                # Approved (active_kid) AND recently provisioned — skip stale slots
                # (retired/sim devices that will never send a first SoH).
                if (did and d.get("active_kid")
                        and (now - int(d.get("_ts", 0))) <= PROVISIONED_SEED_MAX_AGE_S):
                    out.append({"device_id": did, "site": d.get("site") or ""})
        except Exception as e:  # noqa: BLE001 — best-effort seeding
            log.warning("device_slots read failed (provisioned seeding skipped): %s", e)
            return self._prov_cache or []
        self._prov_cache, self._prov_at = out, now
        return out

    async def list_sensors(self) -> list[dict]:
        if self._r is None:
            return []
        now_ms = int(time.time() * 1000)
        ageout_ms = self._cfg.device_ageout_seconds * 1000  # 0 = disabled
        meta = await self._r.hgetall(self._cfg.heartbeat_hash)
        counts = await self._r.hgetall(self._cfg.heartbeat_count_hash)
        # Per-device Barrel Proof (signature) state, stamped by ingest:
        #   verified -> green, failed -> red, unsigned/absent -> yellow.
        # Value is JSON {state, expires_at, enrolled_at, at} (legacy: a bare string).
        try:
            keystates = await self._r.hgetall("sensors:keystate")
        except Exception:
            keystates = {}
        out: list[dict] = []
        for dev, blob in meta.items():
            try:
                m = json.loads(blob)
            except (TypeError, ValueError):
                m = {}
            # Liveness = when audio last REACHED us (recv_ms), so a batch/pull feed
            # whose captured time lags hours (gov blob, Shaw pull) still reads online
            # while actively delivering. Fall back to last_ms (captured) for
            # heartbeats written before recv_ms existed.
            last_ms = int(m.get("last_ms") or 0)
            recv_ms = int(m.get("recv_ms") or 0) or last_ms
            bursts = int(counts.get(dev, 0) or 0)
            origin = m.get("origin", "")
            online = _online(recv_ms, self._cfg.stale_warning_seconds, self._cfg.stale_offline_seconds)
            # Age out long-dead devices (phones / on-device sensors, NOT stations):
            # offline past the cutoff -> drop entirely, ignoring the high lifetime
            # burst count that keeps the stray-prune from ever catching a real, now-
            # decommissioned handset. Stations (gov/argos) stay listed when down.
            if (ageout_ms and origin == "device" and online == "offline"
                    and recv_ms and (now_ms - recv_ms) > ageout_ms):
                continue
            # Prune stray one-off test senders: offline AND a tiny lifetime burst
            # count. Real sensors deliver thousands; a manual ingest probe (e.g.
            # WEBCAM-PROBE-0x) leaves a handful and a heartbeat that never expires.
            # EXEMPT provisioned token feeders (gov blob, Shaw/QST) — they're
            # deliberate deployments, not strays, so keep them listed even when idle.
            thr = self._cfg.stray_prune_min_bursts
            if (thr > 0 and online == "offline" and bursts < thr
                    and origin not in ("gov", "argos")):
                continue
            kf = _key_fields(keystates.get(dev, ""))
            # Gov/blob feeders don't per-device-sign bursts (no Barrel Proof PKI),
            # but they DID authenticate — they need the SAS credential to write to
            # the gov blob. Show that as a distinct green "blob-authenticated"
            # state instead of the yellow "unsigned / no key" (which implies no
            # auth at all). Only when there's no real signed keystate.
            if not kf.get("key_state") and origin in ("gov", "gov-noarchive"):
                kf["key_state"] = "blob"
            out.append({
                "device_id": dev,
                "canonical_id": canonical_sensor_id(dev),
                "site": normalize_site(m.get("site", ""), dev, origin),
                "origin": origin,
                "routing": classify_routing(origin, dev),
                "sample_rate": m.get("sample_rate", ""),
                "lat": _float_or_none(m.get("lat")),
                "lon": _float_or_none(m.get("lon")),
                # Altitude from the audio heartbeat — the ONLY location source for
                # sources with no SoH (gov stations); phones override via read_soh.
                "altitude": _float_or_none(m.get("alt")),
                "bursts": bursts,
                "last_audio_ms": recv_ms,
                "online": online,
                "edge": False,
                "ring": m.get("ring") or m.get("last_ring") or "quad",
                **kf,
            })

        # Edge sensors (Stillhouse): they run the detector on-device and deliver
        # NO continuous audio — only signed SoH heartbeats (/v1/soh) + detections.
        # So they never appear in sensors:audio. Add a row for any SoH device not
        # already listed, with liveness taken from the SoH clock instead of audio.
        try:
            soh_all = await self._r.hgetall("sensors:soh")
        except Exception:
            soh_all = {}
        for dev, blob in soh_all.items():
            if dev in meta:
                continue  # already an audio row; read_soh overlays its SoH fields
            try:
                d = json.loads(blob)
            except (TypeError, ValueError):
                continue
            soh_at_ms = int(d.get("at") or 0) * 1000  # set_soh stamps `at` in seconds
            origin = "device"
            online = _online(soh_at_ms, self._cfg.stale_warning_seconds,
                             self._cfg.stale_offline_seconds)
            # Same age-out for SoH-only devices (edge sensors): drop when dead past
            # the cutoff. These are origin="device" too, so no station is affected.
            if (ageout_ms and online == "offline"
                    and soh_at_ms and (now_ms - soh_at_ms) > ageout_ms):
                continue
            kf = _key_fields(keystates.get(dev, ""))
            out.append({
                "device_id": dev,
                "canonical_id": canonical_sensor_id(dev),
                "site": normalize_site("", dev, origin),
                "origin": origin,
                "routing": classify_routing(origin, dev),
                "sample_rate": "",
                "lat": _float_or_none(d.get("latitude")),
                "lon": _float_or_none(d.get("longitude")),
                "altitude": _float_or_none(d.get("altitude")),
                "bursts": 0,               # edge: no audio bursts by design
                "last_audio_ms": 0,
                "last_soh_ms": soh_at_ms,
                "online": online,          # liveness from the SoH heartbeat
                "edge": True,              # on-device detector — no audio expected
                **kf,
            })

        # Provisioned-but-silent units: a device APPROVED in the admin
        # (device_slots.active_kid set) that hasn't sent its first signed SoH yet
        # is in neither sensors:audio nor sensors:soh, so it would be invisible for
        # ~1 min after approval. Seed a lightweight "awaiting first SoH" row from
        # the approved-device catalog so a freshly-provisioned unit shows at once.
        # Best-effort: _provisioned_devices() returns [] if the catalog is off.
        seen = {r["device_id"] for r in out}
        for pd in await self._provisioned_devices():
            dev = pd["device_id"]
            if dev in seen:
                continue
            origin = "device"
            out.append({
                "device_id": dev,
                "canonical_id": canonical_sensor_id(dev),
                "site": normalize_site(pd.get("site", ""), dev, origin),
                "origin": origin,
                "routing": classify_routing(origin, dev),
                "sample_rate": "",
                "lat": None, "lon": None, "altitude": None,
                "bursts": 0,
                "last_audio_ms": 0,
                "last_soh_ms": 0,
                "online": "offline",       # no heartbeat received yet
                "edge": True,
                "awaiting_soh": True,      # approved; first SoH not yet delivered
                **_key_fields(keystates.get(dev, "")),
            })
        return sorted(out, key=lambda d: d["device_id"])

    async def read_soh(self) -> dict[str, dict]:
        """Per-device SoH from the signed `/v1/soh` path (Redis sensors:soh), mapped
        to the admin's snake_case fields — the transport-neutral replacement for IoT
        twin SoH (devices.py does the same mapping from twins)."""
        if self._r is None:
            return {}
        try:
            raw = await self._r.hgetall("sensors:soh")
        except Exception:
            return {}
        # Per-device delivery latency (ingest received_ms - device captured_ms).
        try:
            lat_raw = await self._r.hgetall("sensors:latency")
        except Exception:
            lat_raw = {}
        out: dict[str, dict] = {}
        for dev, blob in raw.items():
            try:
                d = json.loads(blob)
            except (TypeError, ValueError):
                continue
            lat = {}
            if dev in lat_raw:
                try:
                    lat = json.loads(lat_raw[dev])
                except (TypeError, ValueError):
                    lat = {}
            bp = d.get("batteryPercent")
            temp_dc = d.get("batteryTemperatureDeciC")
            out[dev] = {
                "battery_percent": bp if isinstance(bp, (int, float)) and bp >= 0 else None,
                "battery_temp_c": (temp_dc / 10.0) if isinstance(temp_dc, (int, float)) else None,
                "charging": d.get("charging"),
                "power_state": _power_state(d),
                "cell_rssi_dbm": d.get("cellularRssiDbm"),
                "wifi_rssi_dbm": d.get("wifiRssiDbm"),
                "network_type": (d.get("networkType") or "").lower(),
                "soh_reported_ms": d.get("sohReportedAtMs"),
                "device_type": d.get("deviceType"),
                "app_version": d.get("appVersion"),
                "lat": d.get("latitude"),
                "lon": d.get("longitude"),
                "altitude": d.get("altitude"),
                "soh_at": d.get("at"),
                "cpu_usage_pct": d.get("cpuUsagePercent"),
                "cpu_temp_c": d.get("cpuTempC"),
                "gpu_temp_c": d.get("gpuTempC"),
                "last_crash": d.get("lastCrash"),
                "thermal_state": d.get("thermalState"),
                "thermal_zones": d.get("thermalZones"),
                "battery_voltage_mv": d.get("batteryVoltageMv"),
                "battery_health": _BATTERY_HEALTH.get(d.get("batteryHealth")),
                "free_disk_bytes": d.get("freeDiskBytes"),
                # Capture health + mic source (Bonded ≥3.42/3.43). audio_input:
                # "wired-headset" = external 3.5mm mic, "builtin" = on-board mic.
                "capture_active": d.get("captureActive"),
                "capture_restarts": d.get("captureRestarts"),
                "capture_escalations": d.get("captureEscalations"),
                "capture_recycles": d.get("captureRecycles"),
                "audio_input": d.get("audioInput"),
                # Delivery latency from the ingest (received - captured); negative =
                # device clock ahead. ewma is the smoothed value for the row badge.
                "delivery_latency_ms": lat.get("last_ms"),
                "delivery_latency_ewma_ms": lat.get("ewma_ms"),
                # Monitor↔gov pairing inputs (Gauger health monitors report these).
                "monitor_type": d.get("monitorType"),
                "enrollment_id": d.get("enrollmentId"),
                "loc_fix_age_s": d.get("locationFixAgeS"),
            }
        return out

    async def read_soh_raw(self, device_id: str) -> dict | None:
        """The full latest SoH doc for ONE device, exactly as stored in Redis
        `sensors:soh` (camelCase, schema-less) — powers the 'health' inspector
        panel so every reported field (incl. new ones) is visible without a
        per-field mapping. None when absent."""
        if self._r is None or not device_id:
            return None
        try:
            raw = await self._r.hget("sensors:soh", device_id)
        except Exception:
            return None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return None

    async def read_tracks(self) -> list[dict]:
        """Live fused tracks from the tracker service (Redis `tracks:live`, a
        GeoJSON FeatureCollection written with a TTL — absent key = no tracks).
        Lives here because this repo owns the admin's Redis client; the map
        route filters the features by site RBAC before returning them."""
        if self._r is None:
            return []
        try:
            raw = await self._r.get("tracks:live")
            if not raw:
                return []
            fc = json.loads(raw)
            feats = fc.get("features") or []
            return feats if isinstance(feats, list) else []
        except Exception:
            return []

    async def read_track_history(self, hours: float = 48.0) -> list[dict]:
        """Recent confirmed tracks (Redis hash `tracks:history`, mirrored by the
        tracker with a last_seen_ms stamp and 48 h pruning). Newest first. Lets
        the Tracking page list tracks that already aged out of tracks:live."""
        if self._r is None:
            return []
        try:
            cutoff = int((time.time() - hours * 3600) * 1000)
            raw = await self._r.hgetall("tracks:history")
            feats = []
            for v in raw.values():
                try:
                    f = json.loads(v)
                except (TypeError, ValueError):
                    continue
                if (f.get("properties") or {}).get("last_seen_ms", 0) >= cutoff:
                    feats.append(f)
            feats.sort(key=lambda f: (f.get("properties") or {}).get("last_seen_ms", 0),
                       reverse=True)
            return feats
        except Exception:
            return []

    async def close(self) -> None:
        if self._r is not None:
            await self._r.aclose()
            self._r = None


# android.os.BatteryManager BATTERY_HEALTH_* constants → display text.
_BATTERY_HEALTH = {
    2: "good", 3: "overheat", 4: "dead", 5: "overvoltage", 6: "failure", 7: "cold",
}

# Battery temp (deci-°C) at/above which a plugged-but-idle phone is treated as a
# thermal charge cut even if EXTRA_HEALTH hasn't flipped to overheat yet. Samsung
# charge managers typically suspend charging around 45 °C.
_CHARGE_CUT_TEMP_DECIC = 450


def _power_state(d: dict):
    """Coarse power state from whatever battery fields a sensor actually sends.

    Newer phones (Bonded ≥3.39 / SH ≥1.6) send `batteryPlugged` (raw
    EXTRA_PLUGGED) + `activelyCharging` (STATUS_CHARGING), which lets us separate
    the three plugged-but-not-gaining states the old merged `charging` bool hid:
      - charging      → controller is pushing current
      - plugged_idle  → plugged, not charging (protection cap ~80% / topped off)
      - plugged_hot   → plugged, charging suspended for heat (overheat / hot batt)
      - battery       → unplugged
    Older builds omit the two new keys, and gov/ENSCO stations send no battery
    telemetry at all — degrade gracefully: fall back to the merged `charging`
    bool (still surfacing overheat), and return None when there's nothing to tell.
    """
    health = _BATTERY_HEALTH.get(d.get("batteryHealth"))
    temp_dc = d.get("batteryTemperatureDeciC")
    plugged_raw = d.get("batteryPlugged")
    actively = d.get("activelyCharging")

    # Authoritative path: phone reports the raw plugged flag.
    if isinstance(plugged_raw, int):
        if plugged_raw == 0:
            return "battery"
        if actively is True:
            return "charging"
        hot = health == "overheat" or (
            isinstance(temp_dc, (int, float)) and temp_dc >= _CHARGE_CUT_TEMP_DECIC
        )
        return "plugged_hot" if hot else "plugged_idle"

    # Legacy path: only the merged `charging` bool (plugged || CHARGING || FULL).
    # Can't distinguish actively-charging from capped, but a plugged phone flagged
    # overheat is almost certainly a heat cut. Weight only the health flag here
    # (raw temp alone would mislabel a hot-but-actively-charging phone).
    charging = d.get("charging")
    if charging is True:
        return "plugged_hot" if health == "overheat" else "charging"
    if charging is False:
        return "battery"
    return None


def _float_or_none(value):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _key_fields(raw: str) -> dict:
    """Parse the Barrel Proof keystate (JSON {state,expires_at,enrolled_at}; legacy
    bare string) into row fields for the Sensors stoplight + expire/last-register."""
    if not raw:
        return {"key_state": "", "key_expires_ms": None, "key_enrolled_ms": None}
    try:
        d = json.loads(raw)
        if isinstance(d, dict):
            exp = d.get("expires_at")
            enr = d.get("enrolled_at")
            return {
                "key_state": d.get("state", ""),
                "key_expires_ms": int(exp) * 1000 if exp else None,
                "key_enrolled_ms": int(enr) * 1000 if enr else None,
            }
    except (TypeError, ValueError):
        pass
    return {"key_state": raw, "key_expires_ms": None, "key_enrolled_ms": None}
