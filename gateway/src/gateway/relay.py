"""Bounded burst buffer + upstream relay workers.

Latency design:
  - The HTTP handler only enqueues (microseconds) and returns 202 — the phone
    never blocks on the upstream hop.
  - A pool of workers drains the queue and POSTs to ``ingest`` over a **warm
    keep-alive connection pool** (no per-burst TLS handshake), so the
    gateway->ingest leg is one round-trip, not a fresh handshake each time.
  - The queue is bounded with **drop-oldest** semantics: a sustained upstream
    outage sheds the oldest audio rather than growing memory without bound
    (audio is ephemeral; staying current matters more than every burst).
"""
from __future__ import annotations

import asyncio
import logging
import random
import time

import httpx

log = logging.getLogger("gateway.relay")


class _Burst:
    __slots__ = ("headers", "body", "attempts", "queued_at")

    def __init__(self, headers: dict, body: bytes) -> None:
        self.headers = headers
        self.body = body
        self.attempts = 0
        self.queued_at = time.monotonic()


class Relay:
    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self._q: asyncio.Queue = asyncio.Queue(maxsize=max(1, cfg.queue_max))
        self._client: httpx.AsyncClient | None = None
        self._tasks: list[asyncio.Task] = []
        self.metrics = {
            "received": 0, "forwarded": 0, "rejected_upstream": 0,
            "dropped_full": 0, "dropped_retries": 0,
        }

    async def start(self) -> None:
        limits = httpx.Limits(
            max_keepalive_connections=self.cfg.keepalive_conns,
            max_connections=self.cfg.keepalive_conns + self.cfg.workers,
            keepalive_expiry=self.cfg.keepalive_expiry_s,
        )
        self._client = httpx.AsyncClient(
            verify=self.cfg.verify_tls,
            timeout=self.cfg.upstream_timeout_s,
            limits=limits,
            headers={"connection": "keep-alive"},
        )
        self._tasks = [asyncio.create_task(self._worker()) for _ in range(self.cfg.workers)]
        log.info("relay started: %d workers, queue_max=%d, keepalive=%d",
                 self.cfg.workers, self.cfg.queue_max, self.cfg.keepalive_conns)

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        if self._client:
            await self._client.aclose()

    @property
    def depth(self) -> int:
        return self._q.qsize()

    def enqueue(self, headers: dict, body: bytes) -> bool:
        """Non-blocking. Returns False if the buffer was full (oldest dropped)."""
        self.metrics["received"] += 1
        burst = _Burst(headers, body)
        try:
            self._q.put_nowait(burst)
            return True
        except asyncio.QueueFull:
            try:
                self._q.get_nowait()           # drop oldest
                self.metrics["dropped_full"] += 1
            except asyncio.QueueEmpty:
                pass
            try:
                self._q.put_nowait(burst)
            except asyncio.QueueFull:
                pass
            return False

    async def _worker(self) -> None:
        assert self._client is not None
        while True:
            burst = await self._q.get()
            try:
                await self._deliver(burst)
            except asyncio.CancelledError:
                raise
            except Exception:                  # never let a worker die
                log.exception("worker delivery error")
            finally:
                self._q.task_done()

    async def _deliver(self, burst: _Burst) -> None:
        headers = dict(burst.headers)
        if self.cfg.upstream_token:
            headers["authorization"] = f"Bearer {self.cfg.upstream_token}"
        while True:
            burst.attempts += 1
            try:
                r = await self._client.post(self.cfg.upstream_url, headers=headers, content=burst.body)
                if r.status_code < 300:
                    self.metrics["forwarded"] += 1
                    return
                # 4xx (except 429 rate-limit) is permanent — don't retry forever.
                if 400 <= r.status_code < 500 and r.status_code != 429:
                    log.warning("upstream %s for %s — dropping (permanent)",
                                r.status_code, burst.headers.get("x-device-id"))
                    self.metrics["rejected_upstream"] += 1
                    return
                raise RuntimeError(f"upstream HTTP {r.status_code}")
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise
            except Exception as e:
                if burst.attempts > self.cfg.max_retries:
                    log.warning("giving up on burst from %s after %d attempts: %s",
                                burst.headers.get("x-device-id"), burst.attempts, e)
                    self.metrics["dropped_retries"] += 1
                    return
                base = min(self.cfg.backoff_max_s, self.cfg.backoff_base_s * (2 ** (burst.attempts - 1)))
                await asyncio.sleep(base / 2 + random.random() * base / 2)  # jittered
