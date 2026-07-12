# Drone sensor fleet simulator — long-running Container App.
#
# Writes 5-second FLAC bursts straight to the cloud Redis data plane (no ingest
# hop). The Shaw replay clips are baked in at /app/data/sim_clips so each device
# streams realistic recorded audio; point SIM_AUDIO_SAMPLE_CLIP_DIR elsewhere
# (or set it empty) to fall back to synthetic.
#
# Real 16 kHz drone clips are baked in at /app/data/sim_positives — when the
# fleet schedules a "drone" (drone_mode/drone_prob) one of these is injected so
# the sim produces CONFIRMABLE detections (the 8 kHz replay does not). Keep
# SIM_FLEET_DRONE_MODE=random with a low SIM_FLEET_DRONE_PROB to bound the rate.
#
# Build context is the simulator/ dir; stage the clips into ./data/sim_clips
# first (see scripts / the deploy step) — they live at the repo root otherwise.
FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
# Security: patch build tooling (clears pip/wheel/jaraco.context language CVEs).
RUN pip install --no-cache-dir --upgrade pip wheel jaraco.context

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY data/ ./data/

ENV PYTHONPATH=/app/src
ENV SIM_AUDIO_SAMPLE_CLIP_DIR=/app/data/sim_clips
ENV SIM_AUDIO_REAL_CLIP_DIR=/app/data/sim_positives
# Forever; honors SIM_* env (REDIS_URL, FLEET_*, MGMT_MODE, ...).
CMD ["python", "-m", "dronesim.main"]
