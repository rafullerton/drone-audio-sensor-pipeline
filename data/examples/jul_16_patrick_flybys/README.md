# Patrick drone-flyby test dataset — 2026-07-16 (PATRICK-006…010)

Per-phone audio from five Patrick sensors covering the 2026-07-16 drone flybys,
for testing the **deployed GANON cascade** (Phantom) against real quad-ring
sensor recordings with known drone-present windows.

## What's here
| file | phone | clip start (UTC) | duration | flybys covered | GANON recall |
|------|-------|------------------|----------|----------------|--------------|
| `patrick-006.flac` | PATRICK-006 | 18:20:18Z | ~102 min | 6 / 6 | 4/6 |
| `patrick-007.flac` | PATRICK-007 | 18:20:18Z | ~117 min | 6 / 6 | 6/6 |
| `patrick-008.flac` | PATRICK-008 | 18:20:18Z | ~119 min | 6 / 6 | 3/6 |
| `patrick-009.flac` | PATRICK-009 | 18:20:18Z | ~114 min | 6 / 6 | 6/6 |
| `patrick-010.flac` | PATRICK-010 | 18:48:45Z | ~72 min  | 4 / 6 | 3/4 |

All **16 kHz mono FLAC** (native phone rate). `ground_truth.json` has the six
flyby windows (UTC) plus, per phone, each covered flyby's offset in that clip
(`off_start_s` / `off_end_s`). PATRICK-010's hour-18 archive begins ~18:48Z, so
it misses the first two flybys (18:25, 18:29).

Overall deployed-GANON recall: **22/28 (79%)** — see `_results_s1_0.5.json`.

## The GANON under test = exactly what's deployed
`run_ganon.py` loads the staged `validator/ganon_v4_pkg` with the detection
config the **live `drone-audio-validator` loads**
(`VALIDATOR_GANON_V4_DET_CONFIG = cascade_shaw_drone_8.2WAV_s1_0.5.json`:
stage-1 TP/FP threshold 0.5, stage-2 0.0, template correlation high/low 0.3) and
`templates_shaw_drones_2temps.npz`, at **8 kHz**. Each flyby window is
downsampled 16 kHz → 8 kHz at run time — exactly how production feeds the
cascade (its config is 8 kHz).

To A/B a different cascade, point `DETECTION_CONFIG` in `run_ganon.py` at another
config JSON in the pkg (e.g. the `stage10.0_stage20.0` variant — note its
filename is misleading, its stage-1 threshold is 0.98).

## How it was built (`build_dataset.py`)
- **Flyby times** come from `~/Downloads/Jul-16th-merged-output.csv` — a merged
  DJI flight log (three flights on 2026-07-16). Airborne windows
  (`height_above_takeoff > 15 ft`, split on >90 s gaps) → **6 flybys**.
- **Audio** comes from the Azure archive
  (`prod/PATRICK-00X/2026/07/16/HH.flac` + the sibling `manifests/` prefix,
  16 kHz mono), hours 18–20.
- Timing isn't clean (5 s bursts overlap/gap by fractions of a second), so we
  **don't crop tight** — one continuous clip per phone spanning the whole flyby
  block + 5 min on each side, with individual flybys annotated.
- UTC→FLAC-offset is exact: each hour manifest lists every burst's `captured_ms`
  + `samples`, so an offset is the cumulative sample count before the burst at
  time T (÷ the manifest's 16 kHz rate).

## Reproduce
```bash
# deps (once): a dedicated venv with the GANON-pinned stack
python3 -m venv .venv && .venv/bin/pip install \
    numpy scipy scikit-image "scikit-learn==1.8.0" joblib
#   ^ scikit-learn MUST be 1.8.0 — the TP/FP joblib bundles won't unpickle on
#     other versions (No module named '_loss').

.venv/bin/python build_dataset.py          # re-downloads FLACs/manifests, builds clips + GT
.venv/bin/python run_ganon.py              # deployed GANON over all phones/flybys
.venv/bin/python run_ganon.py PATRICK-006  # one phone
.venv/bin/python run_ganon.py --json out.json   # + structured results
```
Needs the CSV in `~/Downloads` and Azure key-auth (`az login`).

## Caveats
- **These are quad-ring phones** (Patrick = GRANITE/PATRICK codewords), so in
  production the audio flows quad-ring → Angels Envy detector → GANON validator.
  This harness runs GANON **directly** on the archived audio (skips the AE
  gate), so it measures GANON's own recall on the flyby windows, not the full
  cascade's.
- The two consistent misses on multiple phones are the **short tail passes**
  (19:54, 19:57 — 89 s / 65 s) that also show elevated RMS; PATRICK-008 is the
  weak recorder (misses both early high-altitude passes at near-silent RMS 5).
- The flight log is a **single drone**; each phone hears it from its own
  distance, so recall varies by phone geometry, not by a different target.

## Layout
```
jul_16_patrick_flybys/
  patrick-00X.flac        # audio (git-ignored; rebuild via build_dataset.py)
  ground_truth.json       # 6 flyby windows + per-phone clip offsets
  build_dataset.py        # reproducible builder (CSV + Azure archive)
  run_ganon.py            # runs the DEPLOYED GANON (s1_0.5) over the flybys
  _results_s1_0.5.json    # last run's structured results (git-ignored)
  README.md
  .venv/                  # GANON-pinned deps (git-ignored)
  _raw/                   # downloaded hour FLACs + manifests (git-ignored)
```
