# Drone sensor fleet simulator — long-running Container App.
#
# Writes 5-second FLAC bursts straight to the cloud Redis data plane (no ingest
# hop). The Shaw replay clips are baked in at /app/data/sim_clips so each device
# streams realistic recorded audio; point SIM_AUDIO_SAMPLE_CLIP_DIR elsewhere
# (or set it empty) to fall back to synthetic.
#
# Build context is the simulator/ dir; stage the clips into ./data/sim_clips
# first (see scripts / the deploy step) — they live at the repo root otherwise.
FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY data/ ./data/

ENV PYTHONPATH=/app/src
ENV SIM_AUDIO_SAMPLE_CLIP_DIR=/app/data/sim_clips
# Forever; honors SIM_* env (REDIS_URL, FLEET_*, MGMT_MODE, ...).
CMD ["python", "-m", "dronesim.main"]
