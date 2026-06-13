# Split-on-receive resampler — long-running Container App (no ingress).
# audio_bursts (16k) -> soxr antialiased downsample -> audio_bursts_8k (8k),
# the stream the review live spectrogram taps. Own consumer group, so it never
# competes with the detector/archiver.
FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
# Security: patch build tooling (clears pip/wheel/jaraco.context language CVEs).
RUN pip install --no-cache-dir --upgrade pip wheel jaraco.context
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
ENV PYTHONPATH=/app/src
CMD ["python", "-m", "resampler.main"]
