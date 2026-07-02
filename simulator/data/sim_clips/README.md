# Simulator hour clips — real Shaw audio with labeled events

Five 1-hour clips of **real 8 kHz Shaw sensor audio** for replay/simulator use.
Each clip = a real quiet-night ambient hour with **2 confirmed real drones** and
**6 confirmed Angels-Envy false positives** spliced into 8 evenly spaced slots
(7.5 min apart), real ambient running in between.

| clip | background bed (real night hour) | drone slots (s) |
|------|----------------------------------|-----------------|
| sim_hour_01 | SH002 2026-06-05 07Z | 2460, 3360 |
| sim_hour_02 | SH009 2026-06-05 07Z | 660, 2910 |
| sim_hour_03 | SH006 2026-06-05 08Z | 210, 2010 |
| sim_hour_04 | SH002 2026-06-05 08Z | 1560, 2910 |
| sim_hour_05 | SH010 2026-06-05 09Z | 210, 660 |

All 40 spliced events are distinct (no repeats across clips).

## Files
- `sim_hour_NN_8k.wav` — 3600 s, 8 kHz, mono, PCM16 (native Shaw rate).
- `sim_hour_NN_8k.ground_truth.json` — `replay_fleet.py` `flybys` schema
  (`start_s`/`end_s`/`cpa_s` for the 2 real drones) plus a full `events` list
  documenting all 8 placements with provenance (source sensor, original
  timestamp, source WAV, AE score, AST top class for the false positives).
- `INDEX.json` — manifest of all 5 clips and their events.

## Ground truth
- **Real drones** are the only true positives — drawn from the 32 triple-confirmed
  Shaw flyovers (Angels Envy + Kilo + GANON v9 all fired). They are genuinely
  faint (real drones at range sit near the noise floor), so a drone window can be
  quieter than the surrounding ambient — that is realistic, and the window holds
  the exact audio the detectors originally fired on.
- **False positives** are real Angels-Envy false hits (wind, animal, sheep,
  silence, etc. per AST) — an ideal detector should NOT alarm on these.
- Background between events is **unlabeled real night ambient** (deep-night,
  low activity); treat it as negative but it is not hand-verified.

## Replay
```
python scripts/replay_fleet.py --gateway-url <url> --project <proj> \
  --clip simulator/data/sim_clips/sim_hour_01_8k.wav \
  --ground-truth simulator/data/sim_clips/sim_hour_01_8k.ground_truth.json
```
The harness loops the clip and scores detections against the `flybys` windows.
Note: clips are native **8 kHz** (faithful to real Shaw sensors, which is what
the deployed pipeline resamples). Resample to 16 kHz if a consumer requires it.
