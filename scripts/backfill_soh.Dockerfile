# One-off image for the historical-manifest SoH backfill, run as a Container Apps
# Job under the archiver's user-assigned managed identity (which already holds
# Storage Blob Data + Cosmos access). Build from the repo root:
#   az acr build -r droneaudioacrmchmr -f scripts/backfill_soh.Dockerfile \
#       --image drone-audio-soh-backfill:<tag> .
#
# scripts/backfill_manifest_soh.py loads archiver.soh + ingest.soh_history by path
# (ROOT = its parent.parent), so the repo layout is preserved under /app.
FROM python:3.11-slim
RUN pip install --no-cache-dir azure-cosmos azure-identity azure-storage-blob
WORKDIR /app
COPY scripts/backfill_manifest_soh.py scripts/backfill_manifest_soh.py
COPY archiver/src/archiver/soh.py archiver/src/archiver/soh.py
COPY ingest/src/ingest/soh_history.py ingest/src/ingest/soh_history.py
ENTRYPOINT ["python", "scripts/backfill_manifest_soh.py"]
