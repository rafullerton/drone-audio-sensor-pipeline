#!/bin/bash
set -euo pipefail

# Resolve this script's directory so the wrapper works no matter where it's run from.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

python "${SCRIPT_DIR}/ganon_cli_v4.py" \
  --wav             "${SCRIPT_DIR}/00_VALIDATION/SH.SH012.Scell.20260421_162935__SH.SH012.Scell.20260421_162939_stitched.wav" \
  --template-bank   "${SCRIPT_DIR}/templates_drones_2temps.npz" \
  --detection-config "${SCRIPT_DIR}/drone_8.2WAV.json" \
  --config          "${SCRIPT_DIR}/ganon_config_8.2s.json" \
  --output-dir      "${SCRIPT_DIR}/summary_detections_test99" \
  --module-root     "${SCRIPT_DIR}"
