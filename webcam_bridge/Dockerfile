# Public-webcam live-audio bridge — long-running Container App (no ingress).
#
# Resolves a public live stream (YouTube) with yt-dlp and decodes its audio with
# ffmpeg to 16 kHz mono, chops it into 5-second FLAC bursts, and POSTs them to
# the cloud ingest tagged origin=webcam — the same data path as a real phone.
# Management is optional (WEBCAM_MGMT_MODE=local logs telemetry; iothub needs
# per-device .conn files).
FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
# Security: patch build tooling (clears pip/wheel/jaraco.context language CVEs).
RUN pip install --no-cache-dir --upgrade pip wheel jaraco.context

# ffmpeg for decode/resample; yt-dlp is pip-installed (kept current via the image rebuild).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/

ENV PYTHONPATH=/app/src
# Forever; honors WEBCAM_* env.
CMD ["python", "-m", "webcam_bridge.main"]
