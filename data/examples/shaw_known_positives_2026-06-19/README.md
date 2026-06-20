# Eval fixture — GANON v6p ("Phantom") recall on the 87 known Shaw positives

A frozen evaluation set for regression-testing the **GANON v6p validator's recall**
against real, **known** Shaw drone detections. The companion to
[`quiet_room_patrick_2026-06-12`](../quiet_room_patrick_2026-06-12) — that one
measures **false positives** (no drone, every fire is wrong); this one measures
**recall** (drone present, every clip *should* confirm, so a non-fire is a miss).

## What this is

The **87 real Shaw QST field detections** (`SH0xx` stations, 2026-04-09/14/15) —
clips the upstream Argos system flagged as drones. Ground truth: **drone present.**
Each is run through the **production Phantom** (GANON v6p) at two window sizes.

## Headline result

| window | recall (clips confirmed) | fired chunks |
|---|---|---|
| **5 s** (legacy candidate size) | **32/87 (37%)** | 75/599 |
| **10 s** (deployed `validator:win10s-v1`) | **38/87 (44%)** | 83/298 |

The **10 s window recovers +6 clips** — the gain from stitching 2 contiguous
candidate bursts (the validator change deployed 2026-06-19). The remaining ~56%
are a **template-coverage gap**: GANON's 2-template bank (`templates_drones_2temps.npz`)
doesn't match those drones even given a longer window — a separate fix (new
templates), not a window problem.

**This isolates stage 2.** Angels Envy (the detector) fires on ~all of these
(verified separately: 23/24 on a subset; the lone miss was a <2 s clip). So the
cascade's recall loss is at **Phantom, not AE.** See memory `phantom-recall-gap-5s`.

## Files

| file | contents |
|---|---|
| `audio/` | the 87 clips, **FLAC mono 8 kHz** (lossless; GANON-native, matches the quiet-room fixture) |
| `ganon-v6p-5s.jsonl` | per-5 s-chunk GANON v6p decision, one JSON/row |
| `ganon-v6p-10s.jsonl` | per-10 s-chunk GANON v6p decision |
| `manifest.jsonl` | one row/clip: station, audio path, src sha256, duration, per-window confirm + max_corr |
| `summary.json` | machine-readable provenance + aggregate recall |
| `generate.py` | the generator (re-runnable against the source audio + ganon-v4 venv) |

Each `.jsonl` row: `{ver, clip, station, win_s, chunk, off_s, fired, corr, prob_tp}`.

## How it was produced

Each clip is resampled 16 k→8 k mono, chunked into 5 s and 10 s windows, and each
chunk scored with `GanonDetector.detect(pcm16, 8000)` from `jwehlen-cell/ganon-v4`
(the same warm in-process detector the live validator uses), with the **exact
production config**:

- `ganon_config_8.2s.json` · `drone_8.2WAV.json` · `templates_drones_2temps.npz`
- RandomForest TP/FP gate, threshold 0.60 (the always-on confirm gate)

A clip is **confirmed** iff any chunk fires (survives the detection thresholds AND
the RF gate). GANON resamples to 8 k internally, so the 8 k audio here equals the
live validator's result on the 16 k candidate.

> Source audio: `jwehlen-cell/yamnet-drone-detector` `detection-audio/`. Regenerate
> with `generate.py` (paths point at the sibling `yamnet-drone-detector` and
> `ganon-v4` checkouts).

## Cascade JSONL (`ganon-v6p-cascade-{5s,10s}.jsonl`)
Generated like the quiet-room `ganon-v6p-cascade.jsonl`: HGB cascade with **both
stage thresholds = 0.0**, so every detection-peak chunk fires and reports real
`ProbTPStage1` + `ProbTPStage2` (`null/null` = no peak). This is a **diagnostic**
view of the stage-prob distribution — **production gates at `stage1=0.98, stage2=0.0`**
(recall in `summary.json`). Diagnostic shows 65/87 clips have a peak (10s) but only
21/87 reach stage1≥0.98, and the failures score tiny (not near-misses) — the stage1
model, not the threshold, is the recall limiter.
