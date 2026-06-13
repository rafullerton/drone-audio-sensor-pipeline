# Audio ingest service.
FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*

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
