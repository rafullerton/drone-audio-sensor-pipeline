# Audio ingest service.
FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
# Security: patch build tooling (clears pip/wheel/jaraco.context language CVEs).
RUN pip install --no-cache-dir --upgrade pip wheel jaraco.context

# libsndfile backs soundfile, which decodes the mag-i16-flac magnetometer frames
# for anomaly detection. Runtime shared library only, no -dev headers.
RUN apt-get update && apt-get install -y --no-install-recommends libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
ENV PYTHONPATH=/app/src
ENV INGEST_HOST=0.0.0.0
ENV INGEST_PORT=8080
EXPOSE 8080

# Honors INGEST_* env (REDIS_URL, AUTH_TOKEN, ...).
CMD ["python", "-m", "ingest.main"]
