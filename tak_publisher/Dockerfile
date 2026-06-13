# TAK publisher. Default sink=drop (logs CoT, no network) until a TAK endpoint
# exists; set TAKPUB_SINK=tak + TAK host/certs to disseminate for real.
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
ENV TAKPUB_SINK=drop
CMD ["python", "-m", "tak_publisher.main"]
