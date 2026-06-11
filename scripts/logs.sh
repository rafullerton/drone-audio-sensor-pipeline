#!/usr/bin/env bash
# Reliable pipeline log access via Log Analytics (the PERSISTED store) instead of
# `az containerapp logs show`, whose live stream drops with "Kubernetes error
# happened. Closing the connection." under load. Queries are reproducible and
# don't depend on a live websocket.
#
# Usage:
#   scripts/logs.sh <app-substr> [minutes] [grep-substr]
#   scripts/logs.sh detector 15 candidate
#   scripts/logs.sh detector 30 qdepth        # the queue-depth emitter lines
#
# Needs: az login with access to the BattleLabAFTAC Log Analytics workspace.
set -euo pipefail
RG="${RG:-BattleLabAFTAC}"
APP="${1:-detector}"
MINS="${2:-15}"
FILTER="${3:-}"

# Workspace GUID (customerId) backing the Container Apps environment.
WS=$(az containerapp env list -g "$RG" \
  --query "[0].properties.appLogsConfiguration.logAnalyticsConfiguration.customerId" -o tsv)
if [ -z "$WS" ]; then echo "could not resolve Log Analytics workspace" >&2; exit 1; fi

FILT_KQL=""
[ -n "$FILTER" ] && FILT_KQL="| where Log_s has \"$FILTER\""

read -r -d '' KQL <<KQL || true
ContainerAppConsoleLogs_CL
| where TimeGenerated > ago(${MINS}m)
| where ContainerAppName_s has "drone-audio-${APP}"
${FILT_KQL}
| project TimeGenerated, app=ContainerAppName_s, rev=RevisionName_s, Log_s
| order by TimeGenerated asc
| take 500
KQL

echo "# Log Analytics: drone-audio-${APP}, last ${MINS}m${FILTER:+, ~"$FILTER"}"
az monitor log-analytics query --workspace "$WS" --analytics-query "$KQL" \
  --query "[].{t:TimeGenerated, log:Log_s}" -o table
