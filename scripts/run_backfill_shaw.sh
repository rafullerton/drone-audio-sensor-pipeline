#!/usr/bin/env bash
# Launch the Shaw archive backfill. Fetches storage + Cosmos keys via az at
# runtime (nothing secret is stored here) and runs scripts/backfill_shaw.py.
# Usage:  scripts/run_backfill_shaw.sh            # full 7-day run
#         BACKFILL_STATIONS=SH002 BACKFILL_MAX_HOURS=4 scripts/run_backfill_shaw.sh
# Run quietly in the background:
#         nohup scripts/run_backfill_shaw.sh > /tmp/backfill_shaw.log 2>&1 &
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RG=BattleLabAFTAC
SA=droneaudioarchmchmr
COSMOS=drone-audio-detections-mchmr-tx

SAKEY="$(az storage account keys list -g "$RG" -n "$SA" --query '[0].value' -o tsv)"
export ARCHIVER_BLOB_CONNECTION_STRING="DefaultEndpointsProtocol=https;AccountName=${SA};AccountKey=${SAKEY};EndpointSuffix=core.usgovcloudapi.net"
export ARCHIVER_CATALOG_COSMOS_ENDPOINT="https://${COSMOS}.documents.azure.us:443/"
export ARCHIVER_CATALOG_COSMOS_DATABASE="${ARCHIVER_CATALOG_COSMOS_DATABASE:-drone}"
export ARCHIVER_CATALOG_COSMOS_CONTAINER="${ARCHIVER_CATALOG_COSMOS_CONTAINER:-audio_catalog}"
export COSMOS_KEY="$(az cosmosdb keys list -g "$RG" -n "$COSMOS" --type keys --query primaryMasterKey -o tsv)"

exec "$ROOT/.venv-backfill/bin/python" "$ROOT/scripts/backfill_shaw.py"
