# Tracker (Bloodhound) — live multi-sensor track fusion worker. Consumes the
# `detections` stream under its own group, fuses tracks over a sliding window,
# publishes GeoJSON to Redis `tracks:live` for the admin map. Tiny footprint:
# redis + numpy only.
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
CMD ["python", "-m", "tracker.service"]
