"""Posts 5-second FLAC bursts to the Azure ingest — same HTTP contract as the
phone's AudioUploader (metadata headers + FLAC body), identical to the Shaw
bridge. The ingest XADDs to the Redis ``audio_bursts_raw`` stream, so webcam
audio flows through the identical pipeline (AST voice gate -> detector -> ...)
as the phones."""

from __future__ import annotations

import io
import logging
import urllib.request

import numpy as np
import soundfile as sf

log = logging.getLogger("webcam.ingest")


def encode_flac(pcm16: np.ndarray, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, pcm16, sample_rate, format="FLAC", subtype="PCM_16")
    return buf.getvalue()


class IngestClient:
    def __init__(self, cfg) -> None:
        self._url = cfg.ingest.url
        self._token = cfg.ingest.token
        self._origin = cfg.origin

    def post_burst(
        self,
        *,
        device_id: str,
        seq: int,
        captured_ms: int,
        pcm16: np.ndarray,
        sample_rate: int,
        duration_ms: int,
        lat: float,
        lon: float,
        site: str,
    ) -> bool:
        flac = encode_flac(pcm16, sample_rate)
        headers = {
            "x-device-id": device_id,
            "x-seq": str(seq),
            "x-captured-ms": str(captured_ms),
            "x-sample-rate": str(sample_rate),
            "x-duration-ms": str(duration_ms),
            "x-codec": "flac",
            "x-origin": self._origin,
            "x-site": site,
            "x-lat": repr(lat),
            "x-lon": repr(lon),
            "Content-Type": "application/octet-stream",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        req = urllib.request.Request(self._url, data=flac, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return 200 <= r.status < 300
        except Exception as e:
            log.warning("ingest post failed for %s seq=%d: %s", device_id, seq, e)
            return False
