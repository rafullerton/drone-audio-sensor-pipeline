"""Per-device smoothing + suppression gate (Redis-backed).

Ported and simplified from the GCP inference gate. Each device keeps a short
ring buffer of recent burst scores; the gate fires when the seconds of
over-threshold audio in the window reach ``min_seconds_over``. After a fire the
device is suppressed for ``suppression_window_seconds`` and its buffer cleared,
so one drone pass produces one candidate, not a storm.
"""

from __future__ import annotations

import json

import redis.asyncio as aioredis


class Gate:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.gate
        self._client: aioredis.Redis | None = None

    async def connect(self, url: str) -> None:
        self._client = aioredis.from_url(url, decode_responses=True)
        await self._client.ping()

    @staticmethod
    def _scores_key(device_id: str) -> str:
        return f"det:scores:{device_id}"

    @staticmethod
    def _suppress_key(device_id: str) -> str:
        return f"det:suppress:{device_id}"

    async def is_suppressed(self, device_id: str) -> bool:
        assert self._client is not None
        return bool(await self._client.exists(self._suppress_key(device_id)))

    async def is_suppressed_batch(self, device_ids: list[str]) -> set[str]:
        """One round-trip for the whole read instead of one EXISTS per burst.
        Returns the subset of device_ids currently suppressed."""
        assert self._client is not None
        if not device_ids:
            return set()
        async with self._client.pipeline(transaction=False) as pipe:
            for d in device_ids:
                pipe.exists(self._suppress_key(d))
            res = await pipe.execute()
        return {d for d, exists in zip(device_ids, res) if exists}

    async def append_batch(self, entries: list[dict]) -> list[list[dict]]:
        """Append every burst's score in ONE round-trip and return each one's
        resulting buffer. ``entries`` items: device_id, seq, ts_ms, drone_score,
        frame_s. Commands run in order, so multiple bursts for the same device in
        a read still accumulate correctly."""
        assert self._client is not None
        if not entries:
            return []
        async with self._client.pipeline(transaction=False) as pipe:
            for e in entries:
                key = self._scores_key(e["device_id"])
                payload = json.dumps({
                    "seq": e["seq"], "ts": e["ts_ms"],
                    "drone": e["drone_score"], "frame_s": e["frame_s"],
                })
                pipe.lpush(key, payload)
                pipe.ltrim(key, 0, self._cfg.score_buffer_size - 1)
                pipe.expire(key, self._cfg.state_ttl_seconds)
                pipe.lrange(key, 0, -1)
            res = await pipe.execute()
        # 4 results per entry; the lrange (every 4th) is the buffer.
        return [[json.loads(r) for r in res[i * 4 + 3]] for i in range(len(entries))]

    async def append(
        self, device_id: str, *, seq: int, ts_ms: int, drone_score: float, frame_s: float
    ) -> list[dict]:
        assert self._client is not None
        key = self._scores_key(device_id)
        entry = json.dumps({"seq": seq, "ts": ts_ms, "drone": drone_score, "frame_s": frame_s})
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.lpush(key, entry)
            pipe.ltrim(key, 0, self._cfg.score_buffer_size - 1)
            pipe.expire(key, self._cfg.state_ttl_seconds)
            pipe.lrange(key, 0, -1)
            _, _, _, raw = await pipe.execute()
        return [json.loads(r) for r in raw]

    def evaluate(self, buffer: list[dict]) -> tuple[bool, float, float, float, int]:
        """Return (should_fire, seconds_over, avg, peak, over_count)."""
        if not buffer:
            return (False, 0.0, 0.0, 0.0, 0)
        scores = [float(b["drone"]) for b in buffer]
        avg = sum(scores) / len(scores)
        peak = max(scores)
        over = [b for b in buffer if float(b["drone"]) >= self._cfg.threshold]
        seconds_over = sum(float(b.get("frame_s") or 0.0) for b in over)
        return (seconds_over >= self._cfg.min_seconds_over, seconds_over, avg, peak, len(over))

    async def mark_suppressed(self, device_id: str, detection_id: str) -> None:
        assert self._client is not None
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.set(
                self._suppress_key(device_id),
                detection_id,
                ex=self._cfg.suppression_window_seconds,
            )
            pipe.delete(self._scores_key(device_id))
            await pipe.execute()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
