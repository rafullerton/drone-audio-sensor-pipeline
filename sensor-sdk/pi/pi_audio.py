"""Continuous 16 kHz mono capture on a Raspberry Pi, sliced into 5-second FLAC bursts.

Uses `arecord` (ALSA) as a long-lived child process writing raw S16_LE to a pipe,
and the `flac` CLI to encode each window. Both ship in the Raspberry Pi OS repos,
which avoids building PyAudio/numpy on a Pi 3B — a 1 GB board where a pip build
of scientific wheels is slow and fragile.

WHY A SINGLE LONG-LIVED arecord, not one per burst: spawning a recorder every 5
seconds loses audio in the gap between processes and re-runs ALSA's startup
latency each time. One continuous stream gives gapless coverage, and window
boundaries become pure arithmetic on the byte count.

TIMESTAMP DISCIPLINE: `captured_ms` must be the wall-clock time of the FIRST
sample in the window, and the pipeline windows and archives on it. Deriving it
from `time.time()` at the moment a window completes accumulates scheduler jitter
and drifts on a loaded Pi. Instead an anchor (wall clock, monotonic) is taken
when the stream starts and each window's timestamp is computed from the exact
sample count. If the wall clock steps (NTP correcting a Pi's RTC-less boot) the
anchor is re-taken, since after a step the old anchor describes a different epoch.
"""

from __future__ import annotations

import os
import re
import subprocess
import time

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_BYTES = 2                      # S16_LE
WINDOW_S = 5
WINDOW_SAMPLES = SAMPLE_RATE * WINDOW_S
WINDOW_BYTES = WINDOW_SAMPLES * CHANNELS * SAMPLE_BYTES     # 160,000
# A wall-clock jump larger than this means NTP stepped us, not drift.
_STEP_THRESHOLD_S = 2.0


class CaptureError(RuntimeError):
    pass


class AudioCapture:
    """Yields `(flac_bytes, captured_ms, sequence)` — one tuple per 5 s window."""

    def __init__(self, device: str = "default", *, gain_db: float = 0.0,
                 flac_level: int = 5) -> None:
        self.device = device
        self.gain_db = gain_db
        # -5 is a good Pi 3B tradeoff: ~55% of PCM size for ~25 ms of CPU per
        # window. -8 buys a few percent for several times the CPU.
        self.flac_level = flac_level
        self._proc: subprocess.Popen | None = None
        self._samples = 0                 # samples emitted since the anchor
        self._anchor_wall = 0.0
        self._anchor_mono = 0.0
        self.frames_sent = 0
        self.dropped_frames = 0
        self.restarts = 0
        self.overruns = 0
        # The reason capture is failing, surfaced in SoH. Without this an
        # unusable ALSA device looks identical to a healthy-but-silent sensor:
        # the restart counter climbs and nothing says why.
        self.last_capture_error = ""
        self.resolved_device = device

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._proc is not None:
            self.stop()
        self.resolved_device = resolve_device(self.device)
        cmd = [
            "arecord", "-D", self.resolved_device, "-t", "raw",
            "-f", "S16_LE", "-r", str(SAMPLE_RATE), "-c", str(CHANNELS),
            "-q",
            # Keep ALSA's own buffer small so a stall surfaces as a short read
            # here rather than as minutes of stale audio replayed later.
            "--buffer-time=500000",
        ]
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, bufsize=0)
        except FileNotFoundError as exc:
            raise CaptureError("arecord not found — apt install alsa-utils") from exc
        self._reanchor()

    def _reanchor(self) -> None:
        self._anchor_wall = time.time()
        self._anchor_mono = time.monotonic()
        self._samples = 0

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    # -- capture -----------------------------------------------------------

    def _read_exact(self, n: int) -> bytes:
        """Read exactly n bytes from the recorder, or raise. A short read means
        arecord died (USB mic yanked, ALSA device disappeared, brownout reset the
        USB bus) — the caller restarts the stream."""
        assert self._proc is not None and self._proc.stdout is not None
        chunks: list[bytes] = []
        got = 0
        while got < n:
            block = self._proc.stdout.read(n - got)
            if not block:
                err = b""
                if self._proc.stderr is not None:
                    try:
                        err = self._proc.stderr.read() or b""
                    except Exception:
                        pass
                raise CaptureError(f"arecord ended: {err.decode('utf-8', 'replace')[:200]}")
            chunks.append(block)
            got += len(block)
        return b"".join(chunks)

    def windows(self):
        """Generator of (flac_bytes, captured_ms, sequence). Restarts the recorder
        on failure with backoff; never raises for a recoverable capture fault.

        BACKOFF IS RESET ONLY BY A SUCCESSFUL READ, never by a successful
        `start()`. An unusable ALSA device lets arecord launch and then fails on
        the first read — so resetting on spawn made the backoff never grow and
        the loop hammered a restart every second (observed: 235 restarts in 5.4
        minutes on a Pi with no capture device).
        """
        backoff = 1.0
        while True:
            if self._proc is None or self._proc.poll() is not None:
                try:
                    self.start()
                except CaptureError as exc:
                    self.restarts += 1
                    self.last_capture_error = str(exc)[:300]
                    time.sleep(min(30.0, backoff))
                    backoff = min(30.0, backoff * 2)
                    continue
            try:
                pcm = self._read_exact(WINDOW_BYTES)
            except CaptureError as exc:
                self.restarts += 1
                self.dropped_frames += 1
                self.last_capture_error = str(exc)[:300]
                self.stop()
                time.sleep(min(30.0, backoff))
                backoff = min(30.0, backoff * 2)
                continue
            backoff = 1.0            # a real window arrived: the device works
            self.last_capture_error = ""

            captured_ms = self._window_start_ms()
            self._samples += WINDOW_SAMPLES
            try:
                flac = encode_flac(pcm, level=self.flac_level)
            except Exception:
                self.dropped_frames += 1
                continue
            self.frames_sent += 1
            yield flac, captured_ms, self.frames_sent - 1

    def _window_start_ms(self) -> int:
        """Wall-clock ms of this window's first sample, from the sample counter.

        Re-anchors if the wall clock has stepped relative to the monotonic clock —
        which happens on a Pi the first time NTP corrects an RTC-less boot.
        """
        elapsed_mono = time.monotonic() - self._anchor_mono
        expected_wall = self._anchor_wall + elapsed_mono
        if abs(time.time() - expected_wall) > _STEP_THRESHOLD_S:
            # Clock stepped: the sample counter still describes real elapsed
            # audio, so rebase the anchor to keep future stamps correct.
            self._anchor_wall = time.time() - elapsed_mono
        start_s = self._anchor_wall + (self._samples / float(SAMPLE_RATE))
        return int(start_s * 1000)

    # -- telemetry ---------------------------------------------------------

    def soh(self) -> dict:
        alive = self._proc is not None and self._proc.poll() is None
        return {
            "captureActive": alive,
            "microphoneActive": alive,
            "audioInput": self.device,
            "audioDeviceResolved": self.resolved_device,
            "framesSent": self.frames_sent,
            "droppedFrames": self.dropped_frames,
            "captureRestarts": self.restarts,
            # Why capture is failing. Empty when healthy.
            "lastCaptureError": self.last_capture_error,
            "captureDevicesFound": len(detect_capture_devices()),
            "lastSeq": max(0, self.frames_sent - 1),
            "sampleRate": SAMPLE_RATE,
            "windowSeconds": WINDOW_S,
        }


def encode_flac(pcm_s16le: bytes, *, level: int = 5) -> bytes:
    """Encode raw mono 16 kHz S16_LE PCM to FLAC. The pipeline's detector expects
    FLAC in the burst body; `--endian=little --sign=signed` must match arecord's
    S16_LE output exactly or the audio decodes as noise."""
    proc = subprocess.run(
        ["flac", f"-{level}", "--silent", "--force-raw-format",
         "--endian=little", "--sign=signed",
         f"--sample-rate={SAMPLE_RATE}", f"--channels={CHANNELS}",
         "--bps=16", "-o", "-", "-"],
        input=pcm_s16le, capture_output=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise CaptureError(f"flac encode failed: {proc.stderr.decode('utf-8', 'replace')[:200]}")
    return proc.stdout


def list_devices() -> str:
    """`arecord -l` output — for the installer to help pick a USB mic."""
    try:
        return subprocess.run(["arecord", "-l"], capture_output=True,
                              text=True, timeout=5).stdout
    except Exception as exc:
        return f"(could not list capture devices: {exc})"


_CARD_RE = re.compile(r"^card (\d+):.*?device (\d+):", re.MULTILINE)


def detect_capture_devices() -> list[str]:
    """Every ALSA capture endpoint as a `plughw:CARD,DEV` string, in card order.

    `plughw` rather than `hw` on purpose: most USB microphones only run at 44.1 or
    48 kHz, and plughw lets ALSA resample to the 16 kHz the pipeline requires.
    A bare `hw` device would simply refuse to open at 16 kHz.
    """
    return [f"plughw:{c},{d}" for c, d in _CARD_RE.findall(list_devices())]


def resolve_device(device: str) -> str:
    """Map the configured device to a concrete ALSA name.

    `auto` picks the first real capture endpoint, which is almost always the
    right answer on a Pi: the board has no built-in capture, so the only card
    present IS the USB microphone. Anything else is passed through untouched.

    This exists because `default` silently resolves to nothing on a Pi with no
    onboard audio (Ubuntu Server, Pi OS Lite), and the resulting failure looks
    like a mysteriously silent sensor rather than a missing microphone.
    """
    if device != "auto":
        return device
    found = detect_capture_devices()
    return found[0] if found else "default"


if __name__ == "__main__":  # python3 pi_audio.py  -> capture 3 windows to /tmp
    print(list_devices())
    cap = AudioCapture(os.environ.get("SENSOR_AUDIO_DEVICE", "default"))
    for i, (flac, ms, seq) in enumerate(cap.windows()):
        path = f"/tmp/burst-{seq}.flac"
        with open(path, "wb") as fh:
            fh.write(flac)
        print(f"{path}  {len(flac):,} bytes  captured_ms={ms}")
        if i >= 2:
            break
    cap.stop()
