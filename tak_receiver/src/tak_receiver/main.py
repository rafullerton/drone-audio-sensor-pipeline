"""TAK CoT test receiver.

asyncio TCP server on :8087. tak_publisher (sink=tak) opens a persistent socket
and writes each CoT event as newline-terminated XML (`<event ...>...</event>\\n`,
plus periodic `a-f-G-E-S` presence heartbeats). We read line by line, parse each
event, and XADD it to a Redis stream so the admin "TAK" tab can show what landed.

Env (prefix TAKRX_): REDIS_URL, PORT (8087), STREAM (cot_received), MAXLEN (500).
Test/diagnostic only — no relay, no EUD management.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from xml.etree import ElementTree as ET

import redis.asyncio as aioredis

log = logging.getLogger("tak_receiver")

REDIS_URL = os.environ.get("TAKRX_REDIS_URL", "redis://localhost:6379/0")
PORT = int(os.environ.get("TAKRX_PORT", "8087"))
STREAM = os.environ.get("TAKRX_STREAM", "cot_received")
MAXLEN = int(os.environ.get("TAKRX_MAXLEN", "500"))

_r: "aioredis.Redis | None" = None


def _parse(raw: bytes) -> dict | None:
    """One CoT XML line -> flat string dict for XADD, or None if unparseable."""
    try:
        root = ET.fromstring(raw.decode("utf-8", "replace"))
    except ET.ParseError:
        return None
    if root.tag != "event":
        return None
    pt = root.find("point")
    det = root.find("detail")
    contact = det.find("contact") if det is not None else None
    remarks = det.find("remarks") if det is not None else None
    grp = det.find("__group") if det is not None else None
    return {
        "uid": root.get("uid", ""),
        "type": root.get("type", ""),
        "how": root.get("how", ""),
        "time": root.get("time", ""),
        "stale": root.get("stale", ""),
        "lat": pt.get("lat", "") if pt is not None else "",
        "lon": pt.get("lon", "") if pt is not None else "",
        "hae": pt.get("hae", "") if pt is not None else "",
        "callsign": contact.get("callsign", "") if contact is not None else "",
        "group": grp.get("name", "") if grp is not None else "",
        "remarks": (remarks.text or "") if remarks is not None else "",
        "received_ms": str(int(time.time() * 1000)),
    }


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    peer = writer.get_extra_info("peername")
    peer_s = f"{peer[0]}:{peer[1]}" if peer else "?"
    log.info("client connected: %s", peer_s)
    n = 0
    try:
        while True:
            line = await reader.readline()
            if not line:               # EOF — peer closed
                break
            line = line.strip()
            if not line:
                continue
            doc = _parse(line)
            if doc is None:
                log.debug("unparseable line from %s: %s", peer_s, line[:120])
                continue
            doc["peer"] = peer_s
            assert _r is not None
            await _r.xadd(STREAM, doc, maxlen=MAXLEN, approximate=True)
            n += 1
    except (ConnectionResetError, asyncio.IncompleteReadError):
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("client %s error: %s", peer_s, e)
    finally:
        log.info("client disconnected: %s (received %d events)", peer_s, n)
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def main() -> None:
    global _r
    logging.basicConfig(level=getattr(logging, os.environ.get("TAKRX_LOG_LEVEL", "INFO")),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    _r = aioredis.from_url(REDIS_URL, decode_responses=True)
    await _r.ping()
    server = await asyncio.start_server(_handle, "0.0.0.0", PORT)
    log.info("tak_receiver listening on :%d -> redis stream '%s' (maxlen %d)", PORT, STREAM, MAXLEN)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
