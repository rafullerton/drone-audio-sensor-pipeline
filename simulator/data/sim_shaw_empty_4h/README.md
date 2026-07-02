# Shaw empty-bed soak clip — real drone every 15 minutes

A **4-hour** replay clip for injecting into **one BLANTONS simulated sensor**: a
real **empty/negative Shaw** ambient bed with a **distinct real Shaw drone spliced
in every 15 minutes** (16 events). Ground truth for measuring the deployed
pipeline's recall against a clean negative background.

| property | value |
|----------|-------|
| duration | 4 h (14400 s), 8 kHz mono PCM16 (native Shaw rate) |
| background | real empty Shaw windows, station **SH002** (2580 unique 4 s windows, looped) |
| drones | **16**, one centered in each 15-min slot, ~**60 s** each |
| drone sources | real Shaw flybys (`flyover-data/clips`), 8 distinct stations (SH003/004/007/008/011/013/015/016), all distinct passes |
| false positives | none injected (bed is real negative ambient) |

Event start times (s): `420, 1320, 2220, 3120, 4020, 4920, 5820, 6720, 7620, 8520,
9420, 10320, 11220, 12120, 13020, 13920` — i.e. 7 min into each 15-min slot, empty
on both sides.

## Files
- `shaw_empty_4h_drone15_8k.wav` — the clip (**gitignored**, ~230 MB; rebuild below).
- `shaw_empty_4h_drone15_8k.ground_truth.json` — `flybys` (the 16 drone windows:
  `start_s`/`end_s`/`cpa_s`) + an `events` list with provenance (source station,
  timestamp, and the source window filenames per event).

## Rebuild
```
python simulator/scripts/build_shaw_empty_drone15.py
```
Deterministic from `flyover-data/clips_neg` (bed) + `flyover-data/clips` (drones).

## Inject into one BLANTONS sensor
The simulator's `SampleClipPlayer` has each device pick ONE `.wav` from
`AUDIO_SAMPLE_CLIP_DIR` and stream it as looping 5 s bursts. Point a single
dedicated sensor at this folder (it holds only this clip):
```
SIM_FLEET_SIZE=1 \
SIM_AUDIO_SAMPLE_CLIP_DIR=<repo>/simulator/data/sim_shaw_empty_4h \
python -m dronesim.main        # streams as BLANTONS-001
```
Use an absolute path (resolves regardless of CWD). Or set
`SIM_AUDIO_SAMPLE_CLIP_DIR` for the target sensor in the deployed sim. The `.wav`
is gitignored, so rebuild it (above) on a fresh checkout before pointing the sim here.

## Validation (production cascade + Shaw bank)
- drones detected: **6/16** (consistent with the cascade gate's ~24–44 % Shaw recall)
- empty-window false fires: **0/8** sampled — the negative bed is clean

All 16 events are real drones, so 6/16 is the pipeline's recall, not a dataset
defect. Recall is gated upstream by template coverage (see the cascade fixture).
