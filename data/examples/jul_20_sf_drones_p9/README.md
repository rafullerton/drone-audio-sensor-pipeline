# PATRICK-009 — Security Forces drones, 2026-07-20T16:45–18:00Z (GANON SF config)

Cross-check run for Kyler's new **SF-drone** GANON detection config
(`cascade_SF_drone_8.2WAV_stage10.0_stage20.0.json`, received 2026-07-21). Kyler's
run over the same device/window got ~22 detections (18 TP + 4 FP); this is the
same param file over the same period from the Azure archive audio, summary
detections saved for side-by-side comparison.

## Result

**33 summary detection JSONs** in `summary_detections_sf/` (16:46:22Z →
17:49:46Z; correlations 0.45–0.69; all bands ~350–2280 Hz). Six are
adjacent-chunk pairs of one event — merged that's **~27 distinct events**.
Runtime: 27 s for the 75-min clip (v6p, float32 correlation).

### ⚠️ TP-model finding

Max `ProbTPStage1` across all 33 detections = **0.331** (most < 0.05). This
config only detects SF drones because both TP stage thresholds are **0.0**
(pass-through) — under the deployed cascade gate (stage1 ≥ 0.5) **zero** of
these would confirm. The HGB TP/FP model scores SF drones as noise; promoting
SF detection to prod requires retraining it (these JSONs carry full `Features`
blocks — usable as training rows once human-labeled).

## Config vs deployed (s1_0.5)

| knob | deployed | SF config |
|---|---|---|
| correlation high/low | 0.3 | **0.2** |
| harmonic band | 400–3500 Hz | **400–2250 Hz** |
| harmonic_requirement | 6 | **25** |
| car filter | 100–200 Hz | **off** |
| largest-Hz-gap | [0, 1500] | **[0, 1000]** |
| feature band | 10–3500 Hz | **400–2000 Hz** |
| TP stage1 / stage2 thr | 0.5 / 0.0 | **0.0 / 0.0** |

## How the clip was built (`build_clip.py`)

Azure archive `droneaudioarchmchmr/audio`: `prod/PATRICK-009/2026/07/20/{16,17}.flac`
(+ `manifests/prod/...` for burst-exact offsets). Cut at exactly 16:45:00Z via the
manifest cumulative-sample map, hour 17 appended whole, downsampled 16 kHz→8 kHz
mono s16 (how prod feeds the cascade) → `PK.PATRICK-009.ext.20260720_164500.wav`
(75.1 min; hour 16 has ~3195 s of burst audio in the hour). Standard GANON
filename → summary JSONs carry real UTC times.

Detector: staged `validator/ganon_v4_pkg` (`ganon_cli_v4.py`, v6p) +
`templates_shaw_drones_2temps.npz` + `ganon_config_8.2s.json`; the config's
`/home/kgoddard/...` model paths resolve to the staged `models/` bundles via the
basename fallback.

```bash
python build_clip.py            # pulls archive audio, writes the 8 kHz WAV
PKG=../../../validator/ganon_v4_pkg
python $PKG/ganon_cli_v4.py \
  --wav PK.PATRICK-009.ext.20260720_164500.wav \
  --template-bank $PKG/templates_shaw_drones_2temps.npz \
  --detection-config ./cascade_SF_drone_8.2WAV_stage10.0_stage20.0.json \
  --config $PKG/ganon_config_8.2s.json \
  --module-root $PKG --output-dir ./summary_detections_sf
```

Audio (`*.wav`, `_raw/`) is gitignored — regenerable from the archive via
`build_clip.py`; the JSONs, config, and scripts are the tracked artifacts.
Known count-delta caveats vs Kyler's run: different audio source path (his
external-mic capture vs archive), chunk alignment from clip start, float32
correlation (ours) vs float64 (his).
