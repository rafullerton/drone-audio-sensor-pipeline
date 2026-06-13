# Shaw live-data bridge — long-running Container App (no ingress).
#
# Pulls live audio from the QST API (Keycloak client-credentials auth) for the
# Shaw SH-series sensors and POSTs 5-second FLAC bursts to the cloud ingest,
# tagged origin=argos — same data path as a real phone. Management is optional
# (SHAW_MGMT_MODE=local logs telemetry; iothub needs per-device .conn files).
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
# Forever; honors QST_* (creds) + SHAW_* (bridge) env.
CMD ["python", "-m", "shaw_bridge.main"]
