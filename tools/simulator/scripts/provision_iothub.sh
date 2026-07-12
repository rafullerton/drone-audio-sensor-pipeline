#!/usr/bin/env bash
# Provision the management plane for the simulator: an IoT Hub and one device
# identity per simulated station. Writes a per-device connection string to
# .devices/<device_id>.conn, which the simulator reads in iothub mode.
#
# Hand-managed dev tooling — NOT Terraform. The real IaC for IoT Hub lands in
# the infrastructure piece. This just gets a hub up fast for the simulator.
#
# Requires: az login (Azure Government), the azure-iot CLI extension
#   az extension add --name azure-iot
#
# Usage:
#   ./scripts/provision_iothub.sh                # defaults below
#   RG=BattleLabAFTAC HUB=drone-sim-hub FLEET=10 ./scripts/provision_iothub.sh
set -euo pipefail

RG="${RG:-drone-sim-rg}"
LOCATION="${LOCATION:-usgovvirginia}"
HUB="${HUB:-drone-sim-hub-$RANDOM}"
SKU="${SKU:-S1}"              # S1 = standard; supports C2D + methods + twins
FLEET="${FLEET:-10}"
CONN_DIR="${CONN_DIR:-.devices}"

echo ">> ensuring azure-iot extension"
az extension show --name azure-iot >/dev/null 2>&1 || az extension add --name azure-iot

# Reuse an existing resource group if present (accounts with RG-scoped — not
# subscription-scoped — rights can't create groups). Only create when absent.
if az group show --name "$RG" -o none 2>/dev/null; then
  LOCATION="$(az group show --name "$RG" --query location -o tsv)"
  echo ">> using existing resource group $RG ($LOCATION)"
else
  echo ">> creating resource group $RG ($LOCATION)"
  az group create --name "$RG" --location "$LOCATION" -o none
fi

echo ">> IoT Hub $HUB ($SKU)"
az iot hub create --name "$HUB" --resource-group "$RG" --location "$LOCATION" \
  --sku "$SKU" --partition-count 2 -o none

# Origin tag stamped on every device twin so registered SIM sensors are
# clearly identifiable (and queryable) in Portal / IoT Explorer, consistent
# with the sim/ provenance prefix used on the data plane. Override with
# ORIGIN=prod to register non-simulator identities from the same script.
ORIGIN="${ORIGIN:-sim}"

mkdir -p "$CONN_DIR"
echo ">> registering $FLEET device identities (tagged origin=$ORIGIN) -> $CONN_DIR/"
for i in $(seq 1 "$FLEET"); do
  DEV=$(printf "DRONE-SENSOR-%03d" "$i")
  az iot hub device-identity create --hub-name "$HUB" --device-id "$DEV" -o none 2>/dev/null || true
  # Tag the device twin so it shows/queries as a SIM sensor.
  az iot hub device-twin update --hub-name "$HUB" --device-id "$DEV" \
    --tags "{\"origin\":\"$ORIGIN\",\"environment\":\"$ORIGIN\",\"fleet\":\"patrick-sfb\"}" -o none
  az iot hub device-identity connection-string show \
    --hub-name "$HUB" --device-id "$DEV" --query connectionString -o tsv \
    > "$CONN_DIR/$DEV.conn"
  echo "   $DEV (origin=$ORIGIN)"
done

cat <<EOF

Done. IoT Hub: $HUB  (resource group $RG, $LOCATION)
Connection strings written to $CONN_DIR/

Run the simulator against it:
  export SIM_MGMT_MODE=iothub
  export SIM_MGMT_CONN_DIR=$CONN_DIR
  python -m dronesim.main --fleet-size $FLEET

List only the SIM-tagged sensors (registered devices view):
  az iot hub query --hub-name $HUB \\
    --query-command "SELECT deviceId, tags.origin FROM devices WHERE tags.origin = '$ORIGIN'"

Watch device->cloud telemetry:
  az iot hub monitor-events --hub-name $HUB

Send a command to a device (data plane is unaffected):
  az iot hub invoke-device-method --hub-name $HUB --device-id DRONE-SENSOR-001 \\
    --method-name set_state --method-payload '{"state":"lost"}'

Tear down:
  HUB=$HUB RG=$RG ./scripts/teardown_iothub.sh
EOF
