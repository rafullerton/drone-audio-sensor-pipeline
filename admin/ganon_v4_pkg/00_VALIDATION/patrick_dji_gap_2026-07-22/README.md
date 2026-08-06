# Patrick DJI-flyby gap — GANON recall/FP validation set (2026-07-22)

Known DJI drone flybys on **Patrick** (mobile R&D fleet) are not triggering. Live quad
conversion was **1,571 AE candidates → 7 detections (0.4%)** in a 31-min window. AE nails
them (`ae_drone_score` up to **1.000**), GANON/Phantom discards them. Verified it is **not**
an upstream drop — `audio_bursts` (detector group) and `detection_candidates` (validator
group) were both read to the stream tail, no trim, no lag. The loss is at the validator.

## Contents
- `bursts/pos/` — **70** bursts with `ae_drone_score >= 0.85` (DJI flybys). Filenames:
  `PATRICK-0NN_III_aeSS.flac` (device, index, AE score ×100). FLAC, 16 kHz, 5 s.
- `bursts/neg/` — **70** hard-negative bursts with `ae_drone_score <= 0.05` (quiet /
  road-noise; Patrick sits in heavy car noise).
- `labels.json` — `[[label, device, ae_score], ...]`.
- `sweep_patrick_dji.py` — per-burst harness (warm `GanonDetector`, exact alignment).
- `sweep_results.txt` — full 12-config sweep output.

Run: `<ganon venv>/bin/python sweep_patrick_dji.py` (needs numpy/scipy/scikit-image/
scikit-learn==1.8.0/joblib/soundfile).

## Findings — config tuning does NOT fix this
Scored per-burst vs the 70/70 set. Baseline = `drone_8.2WAV.json`
(high/low_threshold 0.3, harmonic_requirement 10, min_duration 0.45, tp_model_threshold 0.60):

| config | DJI recall | false-positive |
|---|---|---|
| baseline (prod-like) | **0%** | 0% |
| harmonic_req 4 / 2 (alone) | 0% | 0% |
| tp_model_threshold 0.3 (alone) | 0% | 0% |
| min_duration 0.1 | 27% | **80%** |
| threshold 0.2 | 16% | 53% |
| **dur 0.2 + hreq 4 + tp 0.3** (best) | **34%** | **56%** |
| dur 0.15 + hreq 4 + thr 0.25 | 13% | **99%** |

- **No knob mix is acceptable** — every gain in recall floods FP, mostly **car**-classified
  (Platform=car).
- **TP model is not the gate** (tp=0.3 alone → 0% recall; nothing reaches it). Limiters are
  `min_duration` + `harmonic_requirement`.
- **`harmonic_requirement=10` is unsatisfiable** — max harmonics matched per chunk is **8**.
- **Root cause = template mismatch.** DJI correlates against `templates_drones_2temps.npz`
  only as **momentary spikes**, not sustained ridges → strict `min_duration` rejects real
  DJI, and relaxing it admits identical-looking car/noise spikes.

## Ask for the GANON chat
1. **Cut a DJI template** from `bursts/pos/` and add it to the bank; re-run
   `sweep_patrick_dji.py` (uncomment the `dji-template` line) to compare recall/FP.
2. Decide whether `harmonic_requirement` should drop to ≤6 for the quad path.
3. Consider widening/strengthening the car_filter given the FP profile.

Interim (pipeline side): trust AE-high (≥0.9) directly, or route Patrick like the
OWA/Thrifty direct-publish path so flybys surface without GANON validation.
