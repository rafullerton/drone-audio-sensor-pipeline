# device_registry_sync — scheduled Container App Job. Reconciles the live
# sensors:audio heartbeat into the Cosmos `devices` registry, once per cron
# trigger, then exits.
FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
# Security: patch build tooling.
RUN pip install --no-cache-dir --upgrade pip wheel
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
ENV PYTHONPATH=/app/src
CMD ["python", "-m", "device_registry_sync.main"]
