# Shaw audio re-backfill — one-shot Azure Container Apps Job.
# Re-pulls clicky archived Shaw hours from QST's clean /api/v1/audio, re-encodes
# FLAC, overwrites the blob at Cool, refreshes the Cosmos catalog. See
# scripts/backfill_shaw_audio.py. Build with context = repo root:
#   az acr build -r droneaudioacrmchmr -f shaw_backfill/Dockerfile -t shaw-backfill:v1 .
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY shaw_backfill/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY scripts/backfill_shaw_audio.py /app/backfill_shaw_audio.py
COPY scripts/gcp_audio.py /app/gcp_audio.py

ENTRYPOINT ["python", "/app/backfill_shaw_audio.py"]
