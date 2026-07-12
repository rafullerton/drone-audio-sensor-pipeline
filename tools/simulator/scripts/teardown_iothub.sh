#!/usr/bin/env bash
# Delete the simulator's IoT Hub (and optionally its resource group).
#   HUB=drone-sim-hub-12345 RG=drone-sim-rg ./scripts/teardown_iothub.sh
#   DELETE_RG=1 ... ./scripts/teardown_iothub.sh   # also remove the RG
set -euo pipefail

RG="${RG:-drone-sim-rg}"
HUB="${HUB:?set HUB to the hub name to delete}"
CONN_DIR="${CONN_DIR:-.devices}"

echo ">> deleting IoT Hub $HUB"
az iot hub delete --name "$HUB" --resource-group "$RG" -o none || true
rm -f "$CONN_DIR"/*.conn 2>/dev/null || true

if [[ "${DELETE_RG:-0}" == "1" ]]; then
  echo ">> deleting resource group $RG"
  az group delete --name "$RG" --yes --no-wait
fi
echo "done"
