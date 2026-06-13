# Hourly audio archiver — long-running Container App (no ingress).
#
# Consumes the (post-voice-filter) audio_bursts stream and batches an hour of
# FLAC per device into Azure Blob under sim/ or prod/ by origin — the prefixes
# the Terraform storage lifecycle rules key off. Single replica: the hourly
# batcher must own the stream so it produces one file per device-hour.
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
CMD ["python", "-m", "archiver.main"]
