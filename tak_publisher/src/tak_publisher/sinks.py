"""CoT sinks.

  * DropSink  — log only; no network. The default until a TAK endpoint exists.
  * FileSink  — write each CoT XML to a directory (offline inspection / import).
  * TakSink   — persistent TLS socket to a TAK server, reconnect with backoff.
                Built but inactive until host + credentials are configured.
"""

from __future__ import annotations

import asyncio
import logging
import os
import ssl
from typing import Protocol

log = logging.getLogger("tak_publisher.sink")


class Sink(Protocol):
    name: str
    async def connect(self) -> None: ...
    async def send(self, uid: str, xml: bytes, summary: str) -> bool: ...
    async def close(self) -> None: ...


class DropSink:
    """Builds nothing of its own — just reports the CoT it would have sent.
    Keeps the whole pipeline live (consume, dedup, CoT build) without a TAK
    endpoint, so detections can be watched flowing through end to end."""

    name = "drop"

    async def connect(self) -> None:
        log.warning("sink=drop — CoT events are logged, NOT sent (no TAK endpoint yet)")

    async def send(self, uid: str, xml: bytes, summary: str) -> bool:
        log.info("DROP CoT %s | %s", uid, summary)
        log.debug("CoT xml: %s", xml.decode("utf-8", "replace"))
        return True

    async def close(self) -> None:
        pass


class FileSink:
    name = "file"

    def __init__(self, directory: str) -> None:
        self._dir = directory

    async def connect(self) -> None:
        os.makedirs(self._dir, exist_ok=True)
        log.info("sink=file dir=%s", self._dir)

    async def send(self, uid: str, xml: bytes, summary: str) -> bool:
        safe = uid.replace("/", "_")
        path = os.path.join(self._dir, f"{safe}.xml")
        await asyncio.to_thread(_write, path, xml)
        log.info("wrote CoT %s -> %s", uid, path)
        return True

    async def close(self) -> None:
        pass


def _write(path: str, data: bytes) -> None:
    with open(path, "wb") as fh:
        fh.write(data)


class TakSink:
    """Persistent TLS socket to a TAK server. Reconnects with capped backoff;
    a failed write returns False so the pipeline leaves the detection unacked
    for redelivery."""

    name = "tak"

    def __init__(self, cfg) -> None:
        self._cfg = cfg.tak
        # Stable EUD uid for the publisher's presence events.
        self._ping_uid = f"{cfg.cot.uid_prefix}.publisher"
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._delay = 1.0
        # Serializes connect/write between send() and the heartbeat task.
        self._lock = asyncio.Lock()
        self._hb_task: asyncio.Task | None = None

    def _ssl_context(self) -> ssl.SSLContext | None:
        if not self._cfg.use_tls:
            return None
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        if self._cfg.ca_cert:
            ctx.load_verify_locations(self._cfg.ca_cert)
        if self._cfg.client_cert and self._cfg.client_key:
            ctx.load_cert_chain(self._cfg.client_cert, self._cfg.client_key)
        return ctx

    async def connect(self) -> None:
        if not self._cfg.host:
            raise RuntimeError("TAKPUB_TAK_HOST required for sink=tak")
        async with self._lock:
            await self._ensure_connected()
            await self._send_presence_locked()
        if self._cfg.heartbeat_seconds > 0 and self._hb_task is None:
            self._hb_task = asyncio.create_task(self._heartbeat_loop())

    def _presence_xml(self) -> bytes:
        """A real EUD presence event (what ATAK sends periodically) — registers
        the publisher as a connected client on the server, with a fixed marker
        at the configured home point."""
        from datetime import datetime, timedelta, timezone

        now = datetime.now(tz=timezone.utc)
        stale = now + timedelta(seconds=max(3 * self._cfg.heartbeat_seconds, 120.0))
        fmt = "%Y-%m-%dT%H:%M:%S.%fZ"
        return (
            f'<event version="2.0" uid="{self._ping_uid}" type="a-f-G-E-S" how="m-g" '
            f'time="{now.strftime(fmt)}" start="{now.strftime(fmt)}" stale="{stale.strftime(fmt)}">'
            f'<point lat="{self._cfg.presence_lat}" lon="{self._cfg.presence_lon}" '
            f'hae="0.0" ce="9999999" le="9999999"/>'
            f'<detail><contact callsign="{self._cfg.callsign}" endpoint="*:-1:stcp"/>'
            f'<__group name="Cyan" role="Team Member"/>'
            f'<takv device="tak_publisher" platform="drone-audio-pipeline" os="linux" version="1"/>'
            f"</detail></event>"
        ).encode()

    async def _send_presence_locked(self) -> None:
        assert self._writer is not None
        self._writer.write(self._presence_xml() + b"\n")
        await self._writer.drain()

    async def _heartbeat_loop(self) -> None:
        """Keep the TAK session live + verified. Without this, a server restart
        leaves a dead socket whose FIRST write still 'succeeds' (kernel buffer)
        — the event is acked and silently lost. A failed presence drops the
        connection; the next pass (or send) reconnects fresh."""
        while True:
            await asyncio.sleep(self._cfg.heartbeat_seconds)
            try:
                async with self._lock:
                    await self._ensure_connected()
                    await self._send_presence_locked()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("TAK heartbeat failed (%s); dropping connection", e)
                await self._drop_connection()

    async def _ensure_connected(self) -> None:
        if self._writer is not None and not self._writer.is_closing():
            return
        while True:
            try:
                self._reader, self._writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        self._cfg.host, self._cfg.port, ssl=self._ssl_context()
                    ),
                    timeout=self._cfg.connect_timeout_s,
                )
                log.info("connected to TAK %s:%d", self._cfg.host, self._cfg.port)
                self._delay = 1.0
                return
            except Exception as e:
                log.warning("TAK connect failed (%s); retry in %.1fs", e, self._delay)
                await asyncio.sleep(self._delay)
                self._delay = min(self._delay * 2, self._cfg.max_reconnect_delay_s)

    async def send(self, uid: str, xml: bytes, summary: str) -> bool:
        try:
            async with self._lock:
                await self._ensure_connected()
                assert self._writer is not None
                self._writer.write(xml + b"\n")
                await self._writer.drain()
            log.info("sent CoT %s to TAK", uid)
            return True
        except Exception as e:
            log.error("TAK write failed for %s: %s", uid, e)
            await self._drop_connection()
            return False

    async def _drop_connection(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
        self._reader = self._writer = None

    async def close(self) -> None:
        if self._hb_task is not None:
            self._hb_task.cancel()
            try:
                await self._hb_task
            except (asyncio.CancelledError, Exception):
                pass
            self._hb_task = None
        await self._drop_connection()


def build_sink(cfg) -> Sink:
    if cfg.sink == "file":
        return FileSink(cfg.file_dir)
    if cfg.sink == "tak":
        if cfg.tak.host:
            return TakSink(cfg)
        log.warning("sink=tak but TAKPUB_TAK_HOST is empty; falling back to drop")
        return DropSink()
    return DropSink()
