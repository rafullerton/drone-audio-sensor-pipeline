# Eval fixture — GANON v4 / v6 / v6p on quiet-room audio (indoor false positives)

A frozen evaluation block for regression-testing the GANON validator versions
against the **quiet-room false-positive** failure mode, and for validating the
**Angels Envy Triple Oak** −50 dBFS loudness floor that fixes it.

## What this is

A **1-hour-slot block (~28.8 min of captured audio)** from a real phone sensor
(`PHONE-PATRICK-004`, UTC hour **2026-06-12 16:00**) that was sitting in a
**bedroom with no drone present**. Every GANON detection on this audio is a
**false positive** — the ground truth is "no drone."

This hour was chosen because the live pipeline confirmed **17 detections** from
this device in this hour (AE scores 0.93–0.98) — the richest Patrick FP hour in
the detections store.

The phone mic is opened `UNPROCESSED` (no AGC/noise-suppression), so the block is
the true quiet-room noise floor: **overall ≈ −67 dBFS, peak ≈ −40 dBFS**.

## Files

| file | contents |
|---|---|
| `block.wav` | the audio — WAV PCM16 mono **8 kHz**, ~28.8 min. Decoded from the archived hourly FLAC via **ffmpeg/PyAV** (libsndfile mis-decodes the phone's bogus-STREAMINFO FLAC), downmixed mono, resampled 16k→8k. |
| `ganon-v4.jsonl` | per-chunk GANON **v4** output (one JSON object per 5 s chunk) |
| `ganon-v6.jsonl` | per-chunk GANON **v6** output |
| `ganon-v6p.jsonl` | per-chunk GANON **v6p ("Phantom")** output |
| `summary.json` | machine-readable provenance + aggregate results |

Each `.jsonl` row: `{ver, chunk, off_s, fired, corr, prob_tp}`.

## How it was produced

Audio is chunked into **5 s windows** (the production validator candidate size)
and each chunk is scored with `GanonDetector.detect(pcm16, 8000)` from the
`jwehlen-cell/ganon-v4` repo at three commits — the GanonDetector API is stable
across versions, so the only thing that changes is the detection science:

| label | commit | what |
|---|---|---|
| `ganon-v4` | `52e1bf4` | original v4 science (pre-v6-merge) |
| `ganon-v6` | `1d3ab45` | GANON v6 detection science |
| `ganon-v6p` | `83ec233` | v6p "Phantom" (v6 science + perf re-ports) — the **deployed** validator |

All three use the **same** gate config for an apples-to-apples comparison:
`ganon_config_8.2s.json` + `drone_8.2WAV.json` + `templates_drones_2temps.npz`,
RandomForest TP/FP gate (`ganon_tp_fp_model_2026_04_16T0726Z.joblib`, threshold
0.60). sklearn pinned **1.8.0** (the model pickles require it).

## Results (all false positives — no drone present)

| version | chunks | fired (FP) | FP rate |
|---|--:|--:|--:|
| v4   | 346 | **58**  | 0.168 |
| v6   | 346 | **108** | 0.312 |
| v6p  | 346 | **114** | 0.329 |

Overlap: 55 chunks fired by all three; 8 chunks are v6p-only vs v4/v6.

**Takeaway:** the indoor-FP regression is real and ordered **v6p > v6 ≫ v4** — the
newer science fires ~2× more on quiet-room ambient. This is why the production
detector runs the **Angels Envy Triple Oak −50 dBFS RMS loudness floor**
(`DETECTOR_RMS_FLOOR_DBFS=-50`, live since 2026-06-13): this whole block is below
−50 dBFS, so the detector skips it before GANON ever scores it, and none of these
FPs reach the validator in production.

## Using it for eval

```python
import json, soundfile as sf
audio, sr = sf.read("block.wav")          # 8 kHz mono
expected = {r["chunk"]: r for r in map(json.loads, open("ganon-v6p.jsonl"))}
# re-run your candidate GANON build over 5 s chunks and diff fired/corr vs expected.
```

A correct change to GANON (or a new floor/gate) should **reduce** the fired count
on this block toward 0 without regressing real-drone recall (use a positive
fixture for that — not included here).

## TP gate: RandomForest (production) vs HGB 2-stage cascade

The `ganon-v4/v6/v6p.jsonl` files above were scored with the **production
RandomForest TP gate** (`drone_8.2WAV.json`, single `tp_model_threshold = 0.60`),
so each row has **one** `prob_tp` (the RF probability — *not* a cascade stage).

`ganon-v6p-cascade.jsonl` re-scores the same block with the **HGB 2-stage cascade**
(`cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json`, Shaw template bank), with
**both stage thresholds set to 0.0** so every candidate reports `ProbTPStage1` and
`ProbTPStage2`. Cascade config thresholds (production-intended): `stage1 = 0.98`,
`stage2 = 0.0` (stage2 bundle maps to the `__stage3` model).

**Indoor-FP rejection on this block (346 chunks, ALL false positives — no drone):**

| gate | config | FPs that fire |
|---|---|---|
| RandomForest | `drone_8.2WAV.json`, thr 0.60 | **114** |
| HGB cascade  | stage1 ≥ 0.98, stage2 ≥ 0.0 | **2** |
| HGB cascade  | stage1 ≥ 0.98, stage2 ≥ 0.5–0.7 | **1** |
| HGB cascade  | stage1 ≥ 0.98, stage2 ≥ 0.8 | **0** |

The cascade is far more selective against quiet-room ambient than the RF gate
(114 → 2 on this block); `stage2` in the 0.5–0.8 range cleans up the residual.
Tune `stage2` against the TP/FP/FN metrics, not this FP-only block (no positives
here to measure recall).
