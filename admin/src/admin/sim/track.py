"""Track simulation for testing Bloodhound fusion.

Generates a perturbed circular path around a site, advances it in real time,
and injects a detection into the `detections` Redis stream each time the
simulated drone enters a sensor's acoustic radius.

Detection records are tagged:
  validator  = "test_sim"
  device_id  = "TEST-<real_sensor_id>"
  test       = "1"
so historical reviewers can distinguish them from live events.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
import uuid

log = logging.getLogger("admin.sim.track")

DETECTIONS_STREAM = "detections"
TEST_VALIDATOR = "test_sim"
STATE_KEY = "test:track:state"
PATH_KEY = "test:track:path"
STATE_TTL_S = 3600
# Matches the real detector's per-device SUPPRESSION_WINDOW_SECONDS: while the
# drone stays in range, a sensor re-fires this often.
SUPPRESSION_S = 30.0


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def generate_path(
    center_lat: float,
    center_lon: float,
    radius_m: float = 1500.0,
    speed_mps: float = 15.0,
    n_laps: float = 2.0,
    perturb_m: float = 150.0,
    seed: int | None = None,
) -> list[dict]:
    """Waypoints at 1-second intervals for a smooth perturbed circular path.
    Radius walks with mean reversion so the path looks natural but always
    returns toward the nominal circle."""
    rng = random.Random(seed)
    circum = 2 * math.pi * radius_m
    steps_per_lap = max(60, int(circum / speed_mps))
    total_steps = int(steps_per_lap * n_laps)
    cos_lat = math.cos(math.radians(center_lat))

    r_now = radius_m
    waypoints: list[dict] = []
    for i in range(total_steps):
        angle = 2 * math.pi * i / steps_per_lap
        # Mean-reverting random walk on the radius
        r_now += rng.gauss(0, perturb_m * 0.15)
        r_now = r_now + 0.03 * (radius_m - r_now)
        r_now = max(radius_m * 0.5, min(radius_m * 1.65, r_now))

        dlat = r_now * math.cos(angle) / 111_000.0
        dlon = r_now * math.sin(angle) / (111_000.0 * cos_lat)
        waypoints.append({
            "lat": round(center_lat + dlat, 7),
            "lon": round(center_lon + dlon, 7),
            "t_ms": i * 1000,
        })
    return waypoints


def _smooth_centerline(
    waypoints: list[dict], turn_radius_m: float = 4000.0, samples: int = 24,
) -> list[tuple[float, float]]:
    """Polyline through the waypoints with each interior corner replaced by a
    quadratic arc (entry/exit cut back by ~turn_radius). A fixed-wing banks
    through a km-scale turn — it never pivots on a point."""
    pts = [(w["lat"], w["lon"]) for w in waypoints]
    if len(pts) < 3:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        p0, p1, p2 = out[-1], pts[i], pts[i + 1]
        cos_lat = math.cos(math.radians(p1[0]))

        def to_m(a, b):
            return ((b[1] - a[1]) * 111_000.0 * cos_lat, (b[0] - a[0]) * 111_000.0)

        vin_x, vin_y = to_m(p0, p1)
        vout_x, vout_y = to_m(p1, p2)
        d_in = math.hypot(vin_x, vin_y) or 1.0
        d_out = math.hypot(vout_x, vout_y) or 1.0
        cut = min(turn_radius_m, d_in / 2, d_out / 2)
        a = (p1[0] - (vin_y / d_in) * cut / 111_000.0,
             p1[1] - (vin_x / d_in) * cut / (111_000.0 * cos_lat))
        b = (p1[0] + (vout_y / d_out) * cut / 111_000.0,
             p1[1] + (vout_x / d_out) * cut / (111_000.0 * cos_lat))
        out.append(a)
        for k in range(1, samples):
            t = k / samples
            out.append((
                (1 - t) ** 2 * a[0] + 2 * (1 - t) * t * p1[0] + t ** 2 * b[0],
                (1 - t) ** 2 * a[1] + 2 * (1 - t) * t * p1[1] + t ** 2 * b[1],
            ))
        out.append(b)
    out.append(pts[-1])
    return out


def generate_route(
    waypoints: list[dict],
    speed_mps: float = 50.0,
    jitter_m: float = 120.0,
    seed: int | None = None,
    turn_radius_m: float = 4000.0,
) -> list[dict]:
    """1-second steps along a corner-rounded route (fixed-wing profile, e.g.
    Shahed). Interior waypoints become smooth banked turns; a mean-reverting
    CROSS-TRACK wobble stands in for course-hold error — a fixed-wing drone
    flies much straighter than a quad, but not perfectly."""
    rng = random.Random(seed)
    line = _smooth_centerline(waypoints, turn_radius_m)
    out: list[dict] = []
    off = 0.0
    t = 0
    i = 0
    seg_pos = 0.0    # metres consumed within the current centerline segment
    while i < len(line) - 1:
        (la1, lo1), (la2, lo2) = line[i], line[i + 1]
        cos_lat = math.cos(math.radians((la1 + la2) / 2))
        dx = (lo2 - lo1) * 111_000.0 * cos_lat
        dy = (la2 - la1) * 111_000.0
        seg_len = math.hypot(dx, dy)
        if seg_pos >= seg_len or seg_len == 0:
            seg_pos -= seg_len
            i += 1
            continue
        f = seg_pos / seg_len
        nx, ny = -dy / seg_len, dx / seg_len      # left normal (for the wobble)
        off += rng.gauss(0, jitter_m * 0.12)
        off += 0.05 * (0.0 - off)
        off = max(-2 * jitter_m, min(2 * jitter_m, off))
        out.append({
            "lat": round(la1 + (la2 - la1) * f + (ny * off) / 111_000.0, 7),
            "lon": round(lo1 + (lo2 - lo1) * f + (nx * off) / (111_000.0 * cos_lat), 7),
            "t_ms": t * 1000,
        })
        t += 1
        seg_pos += speed_mps
    last = line[-1]
    out.append({"lat": round(last[0], 7), "lon": round(last[1], 7), "t_ms": t * 1000})
    return out


class TrackSim:
    """Async simulation runner. One instance per admin app; only one run at a time."""

    def __init__(self, redis, cosmos=None) -> None:
        self._r = redis
        # Cosmos detections container (write): the admin pages read detections
        # from Cosmos in prod (ADMIN_DETECTIONS_SOURCE=cosmos), so a stream-only
        # injection is invisible to them. Mirror like the validator does.
        self._cosmos = cosmos
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    # ── public API ────────────────────────────────────────────────────────────

    @property
    def running(self) -> bool:
        return bool(self._task and not self._task.done())

    def start_orbit(
        self,
        site: str,
        sensors: list[dict],
        center_lat: float,
        center_lon: float,
        radius_m: float = 1500.0,
        speed_mps: float = 15.0,
        n_laps: float = 2.0,
        detect_radius_m: float = 300.0,
        ring: str = "quad",
        time_scale: float = 1.0,
        start_delay_s: float = 0.0,
    ) -> None:
        path = generate_path(
            center_lat, center_lon,
            radius_m=radius_m, speed_mps=speed_mps, n_laps=n_laps,
            seed=int(time.time()),
        )
        self._launch(site, sensors, path, detect_radius_m, ring, time_scale,
                     start_delay_s)

    def start_route(
        self,
        site: str,
        sensors: list[dict],
        waypoints: list[dict],
        speed_mps: float = 50.0,
        detect_radius_m: float = 5000.0,
        ring: str = "owa",
        time_scale: float = 1.0,
        start_delay_s: float = 0.0,
        turn_radius_m: float = 4000.0,
        jitter_m: float = 120.0,
    ) -> None:
        path = generate_route(waypoints, speed_mps=speed_mps, seed=int(time.time()),
                              turn_radius_m=turn_radius_m, jitter_m=jitter_m)
        self._launch(site, sensors, path, detect_radius_m, ring, time_scale,
                     start_delay_s)

    def _launch(self, site, sensors, path, detect_radius_m, ring,
                time_scale=1.0, start_delay_s=0.0) -> None:
        if self.running:
            return
        self._stop.clear()
        self._task = asyncio.create_task(
            self._run(site, sensors, path, detect_radius_m, ring,
                      max(1.0, min(float(time_scale), 120.0)),
                      max(0.0, min(float(start_delay_s), 60.0)))
        )

    def stop(self) -> None:
        self._stop.set()

    # ── internals ─────────────────────────────────────────────────────────────

    async def _run(
        self,
        site: str,
        sensors: list[dict],
        path: list[dict],
        detect_radius_m: float,
        ring: str,
        time_scale: float = 1.0,
        start_delay_s: float = 0.0,
    ) -> None:
        """time_scale > 1 = fast replay (video capture): wall-clock runs faster
        but detection timestamps stay on the synthetic 1 s/waypoint timeline, so
        the tracker fuses identically to a real-time run. State publishes are
        thinned to ~4/s wall so Redis round-trips don't dominate the replay."""
        publish_every = max(1, int(time_scale / 4))
        total = len(path)
        started_ms = int(time.time() * 1000)
        # sid -> t_ms of last injection. Mirrors the real detector gate: fire on
        # entry, then re-fire every SUPPRESSION_S while the drone stays in range
        # (the per-device suppression window, 30 s as of 2026-07-11).
        last_fire: dict[str, int] = {}
        visited: list[dict] = []
        det_events: list[dict] = []

        await self._r.delete(STATE_KEY, PATH_KEY)
        log.info("track sim start: site=%s sensors=%d path=%d steps detect_r=%.0fm",
                 site, len(sensors), total, detect_radius_m)

        # Pre-run countdown (always real-time, even in fast replay): time to
        # arrange windows / start the screen recording before the drone moves.
        for remaining in range(int(start_delay_s), 0, -1):
            if self._stop.is_set():
                break
            await self._r.set(STATE_KEY, json.dumps({
                "status": f"starting in {remaining}s", "progress": 0,
                "step": 0, "total": total, "time_scale": time_scale,
                "n_detections": 0, "det_events": [],
            }), ex=STATE_TTL_S)
            await asyncio.sleep(1.0)

        for i, wp in enumerate(path):
            if self._stop.is_set():
                break

            visited.append({"lat": wp["lat"], "lon": wp["lon"]})
            now_ms = int(time.time() * 1000)
            t_ms = started_ms + wp["t_ms"]

            for s in sensors:
                slat, slon = s.get("lat"), s.get("lon")
                sid = s.get("device_id", "")
                if slat is None or slon is None or not sid:
                    continue
                dist = _haversine_m(wp["lat"], wp["lon"], float(slat), float(slon))
                if dist <= detect_radius_m:
                    last = last_fire.get(sid)
                    if last is None or (t_ms - last) >= SUPPRESSION_S * 1000:
                        last_fire[sid] = t_ms
                        await self._inject(sid, site, slat, slon, t_ms, now_ms, dist, ring)
                        det_events.append({
                            "sensor_id": sid,
                            "lat": float(slat),
                            "lon": float(slon),
                            "t_ms": t_ms,
                            "dist_m": round(dist),
                        })
                # NOTE: no reset on range-exit — the real det:suppress key runs
                # its full 30 s wherever the drone is, so boundary wobble can't
                # re-fire faster than the window.

            if i % publish_every == 0:
                state = {
                    "status": "running",
                    "progress": round(100 * i / total),
                    "step": i,
                    "total": total,
                    "time_scale": time_scale,
                    "drone": {"lat": wp["lat"], "lon": wp["lon"]},
                    "n_detections": len(det_events),
                    "det_events": det_events[-100:],
                }
                await self._r.set(STATE_KEY, json.dumps(state), ex=STATE_TTL_S)
                # Store full path so far for map rendering
                await self._r.set(PATH_KEY, json.dumps(visited), ex=STATE_TTL_S)

            await asyncio.sleep(1.0 / time_scale)

        final_status = "stopped" if self._stop.is_set() else "complete"
        state = {
            "status": final_status,
            "progress": 100,
            "step": total,
            "total": total,
            "time_scale": time_scale,   # rings keep fading at replay speed
            "drone": path[-1] if path else None,
            "n_detections": len(det_events),
            "det_events": det_events,
        }
        await self._r.set(STATE_KEY, json.dumps(state), ex=STATE_TTL_S)
        await self._r.set(PATH_KEY, json.dumps(visited), ex=STATE_TTL_S)
        log.info("track sim %s: %d detections fired", final_status, len(det_events))

    async def _inject(
        self,
        sensor_id: str,
        site: str,
        lat: float,
        lon: float,
        captured_ms: int,
        received_ms: int,
        dist_m: float,
        ring: str = "quad",
    ) -> None:
        det_id = f"test-{uuid.uuid4().hex[:12]}"
        fields = {
            "detection_id": det_id,
            "device_id": f"TEST-{sensor_id}",
            "origin": "test",
            "site": site,
            "lat": str(lat),
            "lon": str(lon),
            "ae_peak": "0.88",
            "validator": TEST_VALIDATOR,
            "model_name": TEST_VALIDATOR,
            # ring drives the tracker's acoustic-radius choice (quad 300 m /
            # owa 5 km) — a Shahed-profile injection must fuse as OWA.
            "ring": ring,
            "captured_ms": str(captured_ms),
            "received_ms": str(received_ms),
            "confirmed_ms": str(received_ms),
            "test": "1",
        }
        try:
            await self._r.xadd(DETECTIONS_STREAM, fields)
            log.info("injected detection: sensor=%s dist=%.0fm id=%s", sensor_id, dist_m, det_id)
        except Exception as exc:
            log.warning("detection inject failed: %s", exc)
        # Mirror to Cosmos (validator parity) so the Detections page and the
        # map/tracking views — which read Cosmos in prod — see the test record.
        if self._cosmos is not None:
            doc = {
                "id": det_id,
                "device_id": f"TEST-{sensor_id}",  # partition key
                "origin": "test",
                "captured_ms": float(captured_ms),
                "received_ms": float(received_ms),
                "confirmed_ms": received_ms,
                "site": site,
                "lat": float(lat),
                "lon": float(lon),
                "model_name": TEST_VALIDATOR,
                "ae_peak": 0.88,
                "validator": TEST_VALIDATOR,
                "ring": ring,
                "confirmed": True,
                "test": True,
                "ttl": 86400,  # test records self-expire after a day
            }
            try:
                await self._cosmos.upsert_item(doc)
            except Exception as exc:
                log.warning("cosmos mirror failed for %s: %s", det_id, exc)
