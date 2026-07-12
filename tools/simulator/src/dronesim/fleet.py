"""Fleet orchestrator.

Builds N devices, connects both planes, then drives burst cycles on a fixed
cadence. Each cycle the scheduler decides, per device, whether this burst is
drone or noise, records the decision to a ground-truth log (for scoring the
detector), and fans the bursts out concurrently.

Drone scheduling modes (``FLEET_DRONE_MODE``):
  * ``round_robin`` — exactly one device emits drone each cycle, rotating.
  * ``random``      — each device independently emits drone with ``drone_prob``.
  * ``all_noise``   — negative control; nobody emits drone.
  * ``all_drone``   — saturation test; everybody emits drone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from .config import Config
from .dataplane import RedisDataPlane
from .device import SimulatedDevice
from .fixtures import build_fleet
from .ingest_plane import IngestDataPlane

log = logging.getLogger("dronesim.fleet")


class Fleet:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        # Signed mode: sign + POST to ingest like a real phone (Barrel Proof);
        # else XADD straight to Redis (the stress-test fast path).
        self._data = IngestDataPlane(cfg) if cfg.ingest.signed else RedisDataPlane(cfg)
        self._devices: list[SimulatedDevice] = []
        self._cycle = 0
        self._gt = None  # ground-truth file handle

    async def start(self) -> None:
        await self._data.connect()
        stations = build_fleet(self._cfg.fleet.size)
        self._devices = [
            SimulatedDevice(self._cfg, st, i, self._data) for i, st in enumerate(stations)
        ]
        ramp = self._cfg.fleet.startup_ramp_s
        n = len(self._devices)
        if ramp > 0 and n > 1:
            # Stagger device starts across the ramp window: device i becomes active
            # at i*(ramp/n)s, so fleet load climbs from 0 to full over `ramp` rather
            # than stepping to full in the first cycle (the horizontal cold start).
            spacing = ramp / n

            async def _ramped_start(idx, dev):
                await asyncio.sleep(idx * spacing)
                await dev.start()

            log.info("fleet starting %d devices over a %.0fs ramp", n, ramp)
            await asyncio.gather(*(_ramped_start(i, d) for i, d in enumerate(self._devices)))
        else:
            await asyncio.gather(*(d.start() for d in self._devices))
        if self._cfg.fleet.ground_truth_path:
            self._gt = open(self._cfg.fleet.ground_truth_path, "a", encoding="utf-8")
        if self._devices and self._devices[0].uses_sample_clips:
            src = "sample-clips (sequential replay)"
        elif self._devices and self._devices[0].uses_real_clips:
            src = "real-clips"
        else:
            src = "synthetic"
        log.info(
            "fleet up: %d devices, cadence=%.1fs, drone_mode=%s, audio=%s",
            len(self._devices),
            self._cfg.fleet.cadence_s,
            self._cfg.fleet.drone_mode,
            src,
        )

    def _drone_decisions(self) -> list[bool]:
        n = len(self._devices)
        mode = self._cfg.fleet.drone_mode
        if mode == "all_noise":
            return [False] * n
        if mode == "all_drone":
            return [True] * n
        if mode == "random":
            return [d._rng.random() < self._cfg.fleet.drone_prob for d in self._devices]
        # round_robin (default): one device per cycle, rotating.
        target = self._cycle % n
        return [i == target for i in range(n)]

    async def _emit_at(self, device, *, drone: bool, delay: float):
        """Emit one burst after an intra-cycle phase delay (see _run_cycle)."""
        if delay > 0:
            await asyncio.sleep(delay)
        return await device.emit_burst(drone=drone)

    async def _run_cycle(self) -> None:
        decisions = self._drone_decisions()
        ts = int(time.time() * 1000)
        active = [(d, dr) for d, dr in zip(self._devices, decisions) if d.active]
        # Spread the cycle's bursts evenly across the cadence window instead of
        # firing all N devices at once. Real sensors are not phase-synchronized;
        # a synchronized batch arrives at the single-replica voice gate together
        # and each burst queues behind the others, inflating data->detect latency
        # in a way staggered real traffic never does. Even spacing -> a steady
        # ~N/cadence bursts/sec stream.
        n = len(active)
        spacing = self._cfg.fleet.cadence_s / n if n else 0.0
        # Each device returns a {device_id, label, source} record (or None /
        # Exception). Ground truth is written from the results so sample-clip
        # replay can log the actual source file + offset, not a synthetic label.
        tasks = [
            self._emit_at(device, drone=drone, delay=i * spacing)
            for i, (device, drone) in enumerate(active)
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        errs = [r for r in results if isinstance(r, Exception)]
        for e in errs:
            log.error("burst publish failed: %s", e)
        if self._gt:
            for r in results:
                if isinstance(r, dict):
                    self._gt.write(json.dumps({"ts": ts, "cycle": self._cycle, **r}) + "\n")
            self._gt.flush()
        sample_mode = any(isinstance(r, dict) and r.get("label") == "sample" for r in results)
        n_drone = sum(dr for _, dr in active)
        n_inject = sum(1 for r in results if isinstance(r, dict) and r.get("source") == "positive-inject")
        if sample_mode:
            extra = f" [{n_inject} positive-inject]" if n_inject else ""
            log.info("cycle %d: %d bursts (sample-clip replay)%s", self._cycle, len(tasks), extra)
        else:
            log.info(
                "cycle %d: %d bursts (%d drone, %d noise)%s",
                self._cycle, len(tasks), n_drone, len(tasks) - n_drone,
                f" [{len(errs)} errors]" if errs else "",
            )
        self._cycle += 1

    async def run(self) -> None:
        cadence = self._cfg.fleet.cadence_s
        deadline = (
            time.monotonic() + self._cfg.fleet.duration_s
            if self._cfg.fleet.duration_s > 0
            else None
        )
        # Heartbeat cadence is independent of burst cadence.
        next_heartbeat = 0.0
        hb_interval = self._cfg.management.telemetry_interval_s
        try:
            while True:
                cycle_start = time.monotonic()
                await self._run_cycle()
                if cycle_start >= next_heartbeat:
                    await asyncio.gather(
                        *(d.send_heartbeat() for d in self._devices if d.active),
                        return_exceptions=True,
                    )
                    next_heartbeat = cycle_start + hb_interval
                if deadline and time.monotonic() >= deadline:
                    log.info("duration reached; stopping")
                    break
                elapsed = time.monotonic() - cycle_start
                await asyncio.sleep(max(0.0, cadence - elapsed))
        except asyncio.CancelledError:
            log.info("cancelled; shutting down")
            raise

    async def close(self) -> None:
        await asyncio.gather(*(d.close() for d in self._devices), return_exceptions=True)
        await self._data.close()
        if self._gt:
            self._gt.close()
