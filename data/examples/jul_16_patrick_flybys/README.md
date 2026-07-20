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

## Analysis tools (added 2026-07-19)

Beyond the deployed-GANON recall runner (`run_ganon.py`), these explore the
AE→GANON cascade behavior on PATRICK-007:

- **`ae_sweep.py`** — score the flyby windows with the deployed Angels Envy head
  (YAMNet + `drone_classifier_binary.keras`) per 5 s burst; sweep the AE
  threshold. Shows AE passes only ~26% of drone bursts at the deployed 0.5.
- **`per_burst_ganon.py [config] [out.json]`** — cache GANON fired/corr for every
  burst (no gate, no suppression). Run once per GANON config
  (`cascade_shaw_drone_8.2WAV_s1_0.5.json` = deployed, `cascade_stage1_0.0.json`
  = stage-1 gate off). Feeds the matrices below with no GANON re-runs.
- **`matrix.py [--cache f] SUPP...`** — detections + windows-hit for
  {non-AE, AE 0.1/0.3/0.5} × suppression, from a per-burst cache.
- **`coverage.py [--cache f] SUPP...`** — % of drone-present TIME covered
  (detection + suppression shadow). The metric that matters: deployed
  (AE0.5/30s/s1=0.5) covers only ~12%; GANON stage1=0.0 lifts the same config
  to ~39% at no extra cost.
- **`cascade_sim.py [--supp N] T...`** — full AE→GANON→suppression cascade at
  given AE threshold(s).
- **`scan_range.py {ganon|ae|csv}`** — scan a wider window (17:00–20:17Z) for
  EVERY GANON hit (suppression ignored) across AE {off,0.5,0.1} × GANON stage1
  {0.1,0.0}. Emits `_p7_scan.csv` (committed): one row per hit with
  `in_flyby` (1 = true positive per the DJI log, 0 = false positive). GANON pass
  needs the dataset `.venv` (sklearn 1.8); AE pass needs the yamnet-drone-detector
  `.venv` (TensorFlow).
- **`summary_json_run.py [out_dir]`** — GANON-alone run over the window
  (no AE, no suppression) with `cascade_stage1_0.0.json` (stage1=0, stage2=0,
  corr=0.3), emitting GANON's **native `summary_detection` JSON** (the QST-pipeline
  format: `StartTime`/`Correlation`/`ProbTP{,Stage1,Stage2}`/68 `Features`/
  `QstChunk*`) — one file per hit. Feeds each contiguous hour FLAC as a
  native-named 8 kHz WAV to `ganon_cli_v4.py --wav` (accurate wall-clock times),
  then adds the 8 s `QstChunk*` grid anchored at 17:00:00Z and renames to
  `qstpipe_<idx>_PATRICK007_audio_UNK_<ts>Z_summary_detection_<n>.json`.
  Output committed under `summary_detections_ganon_s0/` (78 detections:
  6/6 flybys hit; 55 in-flyby, 23 off-flyby FPs — stage gates fully open).
- **`raw_hits_run.py [out.csv]`** — EVERY raw GANON hit (the layer *below* the
  summary): one row per template-correlation connected region (corr>=0.3), incl.
  the 100-250 that fall inside a single 8 s window. Forces in-process
  `run_full_mode` (via `ganon_config_8.2s_nochunk.json`, same 27.5 s STFT pad as
  production) and wraps GANON's own `filter_detections_for_chunk` to capture raw
  `Detection`s, mapping each bbox to absolute UTC + Hz. Committed result
  `_p7_raw_hits.csv` (198,022 hits, all 1,475 8 s windows fire). It is
  pre-TP-model and **noise-dominated**: 90% are corr 0.30-0.40 (time-uniform,
  ~18% in-flyby = the flyby time fraction); only 188 hits are corr>=0.6 and 61%
  of *those* are in-flyby — that tail is the real drone, the rest is clutter the
  TP-model exists to reject.

Metric caveat: the `N/6` window-recall in the table above counts a flyby as hit
on a *single* detection — generous on the long passes. Per-8 s-chunk **summary**
recall (each 8 s evaluated like production) is ~24% of windows, ~4% at the
deployed stage-1>=0.5 gate; the raw layer shows correlation signal in every 8 s
window but almost all of it is sub-0.4 noise. The honest recall sits at the
summary layer, not the window count and not the raw count.

Key finding: on 007's faint audio, GANON's own per-burst hit rate is the recall
ceiling. **GANON stage-1 = 0.0** is the strongest cheap lever (doubles hits /
triples time-coverage, AE still gates so no 16× compute); lowering the AE
threshold or the suppression window helps far less and suppression < 30 s
actually *reduces* coverage. Removing AE entirely = ~16× GANON compute for a
modest recall gain. `cascade_stage1_0.0.json` is the stage-1-off GANON config.

`_p7_scan.csv` is the committed reference result; the `_p7_*.json` per-burst
caches and `_scan_raw.json` are git-ignored (regenerable via the scripts).
