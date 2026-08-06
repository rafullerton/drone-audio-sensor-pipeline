#!/bin/bash


python ganon_cli_v6.py \
  --wav /path/to/input.wav \
  --output-dir 00_SUMMARY_DETECTIONS/summary_detections_wav_run \
  --template-bank templates_shaw_drones_2temps.npz \
  --config ganon_config_8.2s.json \
  --detection-config cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json \
  --max-workers 0 \
  --max-detections-per-template 500

# Optional: restrict detection to a sub-window of the WAV
#  --roi-start-utc 2026-04-17T15:00:00Z \
#  --roi-end-utc   2026-04-17T15:08:00Z \

# Optional: debug exports
#  --save-combined-wav              debug_combined.wav \
#  --save-combined-spectrogram-npz  debug_combined_spec.npz \
#  --save-stitched-spectrogram-npz  debug_stitched_spec.npz \

# Optional: verbosity / TP gate behavior
#  --verbose \
#  --detection-verbose \
#  --emit-summary-json-despite-tp-threshold


wait
