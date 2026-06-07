"""Live webcam audio acquisition.

``yt-dlp`` fetches the live stream and pipes mpegts to ``ffmpeg``, which decodes
+ downmixes to mono and resamples to the target rate, emitting raw s16le PCM on
stdout. We read it in fixed ``burst_seconds`` chunks. When the stream ends, a
process dies, or **no audio arrives for ``stall_timeout`` seconds**, the
generator stops/raises and the caller reconnects.

Both child stderrs are captured and the last lines surfaced on failure — a dead
stream (e.g. YouTube 403'ing segments from a datacenter IP) is otherwise
invisible, since yt-dlp can retry forever while producing no stdout.

Mock mode yields synthetic ambient noise at the target rate so the cascade can
be exercised without network access or yt-dlp/ffmpeg installed.
"""

from __future__ import annotations

import logging
import os
import select
import subprocess
import threading
import time
from collections import deque
from typing import Iterator

import numpy as np

log = logging.getLogger("webcam.audio")


class _StderrTail:
    """Drains a child's stderr in a thread, keeping the last few lines."""

    def __init__(self, fh, maxlines: int = 12) -> None:
        self._fh = fh
        self._lines: deque[str] = deque(maxlen=maxlines)
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self) -> None:
        try:
            for raw in iter(self._fh.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    self._lines.append(line)
        except Exception:
            pass

    def text(self) -> str:
        return " | ".join(self._lines)


def _read_exact_timeout(fh, n: int, stall_timeout: float, stop: threading.Event) -> bytes | None:
    """Read exactly ``n`` bytes. Return None on EOF/stop; raise TimeoutError if
    no byte arrives for ``stall_timeout`` seconds (a hung/blocked stream)."""
    fd = fh.fileno()
    chunks: list[bytes] = []
    got = 0
    deadline = time.monotonic() + stall_timeout
    while got < n:
        if stop.is_set():
            return None
        ready, _, _ = select.select([fd], [], [], 1.0)
        if ready:
            b = os.read(fd, n - got)
            if not b:  # EOF
                return None
            chunks.append(b)
            got += len(b)
            deadline = time.monotonic() + stall_timeout
        elif time.monotonic() > deadline:
            raise TimeoutError(f"no audio for {stall_timeout:.0f}s")
    return b"".join(chunks)


def stream_bursts(
    url: str,
    *,
    fmt: str,
    rate: int,
    burst_seconds: float,
    stop: threading.Event,
    client: str = "android_vr",
    stall_timeout: float | None = None,
) -> Iterator[np.ndarray]:
    """Yield int16 mono PCM bursts (length = burst_seconds * rate) from a live URL.

    yt-dlp fetches the live HLS segments (with the right player-client context,
    avoiding the PO-token segment 403s) and muxes mpegts to stdout; our ffmpeg
    only decodes + downmixes + resamples. Letting ffmpeg fetch segments directly
    fails (403) because the signed segment URLs are client/IP-bound.
    """
    burst_n = int(burst_seconds * rate)
    burst_bytes = burst_n * 2  # int16
    if stall_timeout is None:
        stall_timeout = max(30.0, burst_seconds * 6)
    ytdlp = ["yt-dlp", "-q", "--no-warnings", "-f", fmt, "--hls-use-mpegts"]
    if client:
        ytdlp += ["--extractor-args", f"youtube:player_client={client}"]
    ytdlp += ["-o", "-", url]
    ffmpeg = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0",
        "-vn", "-ac", "1", "-ar", str(rate), "-f", "s16le", "pipe:1",
    ]
    yt = subprocess.Popen(ytdlp, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ff = subprocess.Popen(ffmpeg, stdin=yt.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # Let yt-dlp get SIGPIPE if ffmpeg goes away.
    if yt.stdout is not None:
        yt.stdout.close()
    yt_err = _StderrTail(yt.stderr)
    ff_err = _StderrTail(ff.stderr)

    def _diag() -> str:
        return f"yt-dlp[{yt_err.text()}] ffmpeg[{ff_err.text()}]"

    try:
        while not stop.is_set():
            try:
                buf = _read_exact_timeout(ff.stdout, burst_bytes, stall_timeout, stop)
            except TimeoutError as e:
                # Stream hung (commonly YouTube 403 on segments). Surface the
                # child diagnostics and let the caller reconnect.
                raise RuntimeError(f"{e}; {_diag()}") from None
            if buf is None:
                log.info("stream ended for %s; %s", url, _diag())
                break
            yield np.frombuffer(buf, dtype="<i2")
    finally:
        for p in (ff, yt):
            try:
                p.kill()
            except Exception:
                pass
        for p in (ff, yt):
            try:
                p.wait(timeout=5)
            except Exception:
                pass


def mock_bursts(
    *,
    rate: int,
    burst_seconds: float,
    stop: threading.Event,
    seed: int = 0,
) -> Iterator[np.ndarray]:
    """Synthetic ambient bursts, paced at real time (no network)."""
    rng = np.random.default_rng(seed)
    n = int(burst_seconds * rate)
    while not stop.is_set():
        yield (rng.standard_normal(n) * 600).astype(np.int16)
        stop.wait(burst_seconds)
