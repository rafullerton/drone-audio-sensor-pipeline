# AST voice-filter — long-running Container App (no ingress).
#
# Sole consumer of audio_bursts_raw; forwards non-voice bursts to audio_bursts
# (what the detector/archiver/resampler read) and drops voice bursts from Redis
# before they can be archived or AE-scored. Mock voice heuristic by default; add
# torch + the AST checkpoint for the real model.
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
ENV PYTHONPATH=/app/src
CMD ["python", "-m", "ast_filter.main"]
