# GANON CLI — Drone Detection on a Stitched WAV (`00_FOR_JOEW_2026-06-04`)

This folder is a self-contained delivery of the **GANON** drone-detection
pipeline configured to run on a single stitched WAV file. It bundles the CLI
script, its Python module dependencies, the spectrogram + detection configs,
a runnable wrapper, and a known-good validation input/output pair.

The pipeline:

1. Reads a WAV.
2. Builds a whitened spectrogram.
3. Cross-correlates that spectrogram against a bank of drone templates.
4. Thresholds + clusters the response, extracts features, and (optionally)
   gates each candidate through a trained TP/FP classifier.
5. Writes one summary detection JSON per surviving candidate.

---

## ⚠️ Reminders — open follow-ups from the GANON v6 merge

`ganon_cli_v4.py` now carries the **GANON v6** detection science with our
perf/deployment layer re-applied (see `Changes.md`). Still open:

1. **The v6 HGB cascade has not been validated end-to-end here.** The 2-stage
   HistGradientBoosting cascade (`cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json`
   + the `models/...__stage1/__stage3.joblib` bundles) is wired in and its model
   paths resolve in-repo, but the cascade *scoring* was never run in this
   environment (the bundles are external pickles + need sklearn 1.8.0). **Run the
   cascade config end-to-end in the developer's environment and check it against
   v6's expected output before switching production from the RandomForest config
   (`drone_8.2WAV.json`) to the cascade.**

(The second v6-merge deferral — the fused chunk worker — landed in v6p below;
both prior-v4 speedups are now re-ported.)

### GANON v6p "Phantom" — pad-trim + fused worker re-ports, replay config pin (2026-06-11/12)

Version name: **GANON v6p ("Phantom")** — identical v6 detection science, faster
chunked execution. The validator label default is `ganon-v6p`
(`pipeline/validator_ganon_v4.py`, env `GANON_V4_NAME`).

What changed (perf/robustness only, no science):

- **STFT pad-trim re-ported onto v6** (`_stft_safe_pad_samples`): the chunked
  builders shrink the configured 27.5 s/side zero-pad to ~one STFT window
  (0.25 s/side, kept congruent to the config pad modulo the STFT hop), so every
  real spectrogram column is **bit-identical** to the full-pad run. Applies to
  the single-WAV and wav-dir chunk paths (decimation 1 only). Escape hatch:
  `GANON_PAD_TRIM=0` restores the full configured pad.
- **Time-grid snap re-ported** into `_template_chunk_worker`: column times snap
  to the integer-sample grid, so downstream `int(t*fs)` gap checks no longer
  depend on pad-size float rounding (this is what makes the trim provably
  pad-invariant; the pre-merge production replay already behaved this way).
- **Fused template+detect chunk worker** (`_fused_chunk_worker`, default on;
  `GANON_FUSED_CHUNKS=0` restores the two-pool path): template match + threshold
  detection run in ONE worker, and the heavy arrays (spectrogram + responses,
  ~10 MB/chunk) come back to the parent **only for chunks that actually fired**.
  Unlike pre-merge v4's full fusion, the summary/feature/TP-gate/cascade path
  stays in the parent **unchanged** — no scalar-signature refactor, no cascade
  risk. With `stop_after_first` + `min_consecutive_chunks<=1` (the production
  validator config) chunks run **in-process sequentially with no pool at all**
  (also pre-merge behavior) — this was the entire warm per-candidate latency.
- **Replay pinned to the RF config**: `ganon_replay.py` now defaults
  `--detection-config` to `drone_8.2WAV.json` next to the script instead of
  silently inheriting a shell `GANON_DETECTION_CONFIG` (cascade is opt-in via
  flag or env; the chosen config is printed at startup).

**Validation.** Each knob off vs on (`GANON_PAD_TRIM=0`, `GANON_FUSED_CHUNKS=0`,
same code) is **byte-identical** on: the 10-min Shaw drone WAV (59 detections),
ambient WAVs, the wav-dir path, the `stop_after_first` sequential path, and the
stitched-spectrogram NPZ (`--save-stitched-spectrogram-npz`). The validation-WAV
reference reproduces exactly (corr 0.5966, ProbTP 0.733), warm `detect()`
results included. Versus **v6 proper**, outputs differ only through the
time-snap (a correctness fix): ~1e-13 float noise in two drift features, one
detection's start edge ±350 ms, and one extra at-threshold detection (ProbTP
exactly 0.60) on the dense clip.

**Measured (M-series Mac, 4 workers, RF config):**

| Workload | v4 pre-merge | v6 | **v6p** |
|---|--:|--:|--:|
| 10-min Shaw drone WAV (59 det) | 5.3 s | 11.3 s | **5.3–6.7 s** |
| 10-min ambient | 3.0 s | 7.0 s | **2.1–2.9 s** |
| 1-hour ambient | 9.3 s | 47.2 s | **9.6 s** |
| — template stage (1 h) | 8.3 s (incl. detect) | 14.3 s | **7.8 s (incl. detect)** |
| — detect stage (1 h) | (fused) ~0 s | 33.9 s | **0.15 s** |
| Warm `detect()` 5 s candidate (no fire) | — | ~0.9 s | **0.037 s** |
| Warm `detect()` firing candidate | — | ~1.9 s | **0.087 s** |
| Peak tree RSS (1 h) | 1.6 GB | 5.1 GB | **3.2 GB** |

Net: **~5× on whole-blob replay** (back to pre-merge v4 throughput, on the v6
science) and **~24× on the warm validator candidate path** (the two process
pools were ~all of it; the production config now runs pool-free in-process).
Intermediate finding kept for the record: the pad-trim alone bought only ~10 %
wall — the original regression analysis ranked pad work as dominant, but at
whole-blob scale the two-pool pickle traffic was (detect stage: 32 s of a 43 s
trim-only run). Both fixes together restore the fused-v4 shape.

---

## TL;DR — How to run

```bash
# 1) Create a fresh Python 3.11 venv
python3.11 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# 2) Edit drone_8.2WAV.json
#    -- in particular, fix the absolute tp_model_bundle_path or remove it.

# 3) Run the wrapper
chmod +x wrapper_ganon_cli.bash
./wrapper_ganon_cli.bash
```

Output JSON(s) are written to `summary_detections_test99/`.

---

## Folder layout

```
00_FOR_JOEW_2026-06-04/
├── README.md                       <- this file
├── wrapper_ganon_cli.bash          <- one-shot runner (portable, relative paths)
├── requirements.txt                <- pip-installable dependency list
│
├── ganon_cli_v4.py                 <- CLI entry point
├── data_loader.py                  <- WAV (+ optional NDC database) loading
├── template_matcher.py             <- normalized cross-correlation
├── template_bank.py                <- template normalization + helpers
├── template_bank_io.py             <- save/load NPZ template banks
├── detection_utils.py              <- thresholding, clustering, regions
│
├── ganon_config_8.2s.json          <- main GANON config (spectrogram + chunking)
├── drone_8.2WAV.json               <- detection config (thresholds, features, TP gate)
├── templates_drones_2temps.npz     <- template bank (drone spectrogram patches)
│
├── 00_VALIDATION/                  <- known-good input WAV + reference detection JSON
│   ├── SH.SH012.Scell.20260421_162935.json
│   ├── SH.SH012.Scell.20260421_162939.json
│   ├── SH.SH012.Scell.20260421_162935__SH.SH012.Scell.20260421_162939_stitched.wav
│   └── SH.SH012.Scell.20260421_162935__SH.SH012.Scell.20260421_162939_stitched_ganon_v4.json
│
├── summary_detections_test99/      <- output dir written by wrapper_ganon_cli.bash
└── summary_detections_test88/      <- earlier example outputs (reference only)
```

---

## Python files (`.py`)

| File | Responsibility |
|---|---|
| **`ganon_cli_v4.py`** | The command-line entry point. Parses arguments, loads the WAV / configs / templates, drives the spectrogram + detection pipeline, applies the optional TP model gate, and writes summary JSONs. |
| **`data_loader.py`** | Reads waveform audio. The active path for this wrapper is the WAV loader (`scipy.io.wavfile`). It also has an optional NDC database loader (uses `obspy` + `pisces` + `sqlalchemy`) — that branch is auto-skipped if those packages aren't installed, so it's harmless for Joe. |
| **`template_matcher.py`** | Runs normalized cross-correlation between the whitened spectrogram and each template in the bank (`skimage.feature.match_template`), then stacks responses (max / mean). |
| **`template_bank.py`** | Template-side math: normalization (zero-mean / unit-norm), thicken-mask helpers, geometry utilities used during scoring. |
| **`template_bank_io.py`** | Save / load the NPZ template bank (`np.savez_compressed` with object arrays of named template patches). Reads `templates_drones_2temps.npz`. |
| **`detection_utils.py`** | Turns the correlation map into discrete detections: hysteresis thresholding (`high_threshold` / `low_threshold`), connected-component labeling (`scipy.ndimage.label`), bbox / region-mask extraction. |

---

## Config files (`.json`)

### `ganon_config_8.2s.json` — main GANON config

Controls **how the spectrogram is built** and **how the WAV is chunked** before
template matching.

| Section | Field | Value | Meaning |
|---|---|---|---|
| `spectrogram` | `default_decimation` | `1` | No downsampling of the input WAV before STFT. |
|  | `default_window_seconds` | `0.25` | STFT window length (250 ms). |
|  | `default_overlap_percent` | `90` | 90 % overlap between STFT windows (high time resolution). |
|  | `vertical_whiten` | `true` | Per-frequency-bin whitening (kills tonal noise floors). |
|  | `horizontal_whiten` | `true` | Per-time-bin whitening (kills broadband bursts). |
|  | `default_colormap` | `"viridis"` | Used only for any debug-image outputs. |
| `template_chunking` | `enabled` | `true` | Run detection on fixed-length WAV slices. |
|  | `chunk_duration_seconds` | `8.2` | Each chunk is 8.2 s of audio. |
|  | `pad_wav_with_zeros` | `true` | Zero-pad short trailing audio so every chunk is full length. |
|  | `pad_seconds_each_side` | `27.5` | Pad each chunk with 27.5 s of edge context (helps templates that exceed the chunk length). |
|  | `chunk_source` | `"Split loaded WAV"` | Source the chunks from the already-loaded WAV (vs. a chunk WAV directory). |
| `database` / `ndc_defaults` | — | stub `"a"` values | **Unused** in WAV mode. Ignore. They only matter for the optional NDC database loader in `data_loader.py`. |

### `drone_8.2WAV.json` — detection config

Controls **what counts as a detection** and **whether to gate it with a
trained classifier**.

| Field | Value | Meaning |
|---|---|---|
| `detection_source` | `"Stacked Correlation"` | Detect over the stacked (per-template max) correlation map. |
| `threshold_mode` | `"absolute"` | `high_threshold` and `low_threshold` are absolute correlation values (not percentiles). |
| `high_threshold` | `0.3` | Seed any region whose peak correlation ≥ 0.3. |
| `low_threshold` | `0.3` | Grow that region while it stays ≥ 0.3 (hysteresis disabled — both thresholds equal). |
| `min_duration` / `max_duration` | `0.45` / `30.0` | Reject candidates shorter than 0.45 s or longer than 30 s. |
| `min_bandwidth` / `max_bandwidth` | `10.0` / `1000.0` Hz | Reject candidates outside this bandwidth range. |
| `summary_low_freq_max_hz` | `1200.0` | Used by the summary writer to cap low-frequency reporting. |
| `chunk_duration` | `4.1` | Internal sub-chunk used by the detector loop (≠ the 8.2 s WAV chunking above). |
| `car_filter_freq_min_hz` / `_max_hz` | `100` / `200` | Suppress traffic-band noise during scoring. |
| `harmonics_allowed` | `[["test", "cyan", [600, 3500]]]` | One harmonic group, color "cyan", search band 600–3500 Hz. |
| `count_multiple_detections_same_band` | `true` | Don't dedupe overlapping detections in the same band. |
| `harmonic_requirement` | `10` | A candidate must show ≥ 10 harmonic-comb hits inside the allowed band. |
| `reject_gaps` | `true` | Drop candidates with internal silence gaps. |
| `gap_threshold` | `0.001` | Energy below this counts as a "gap". |
| `gap_whitening_min_seconds` | `2.0` | Minimum context for the gap whitener. |
| `min_consecutive_chunks` | `1` | Accept a detection that exists in even one chunk. |
| `stop_after_first_summary_json` | `true` | Write at most one JSON per WAV (one full-recording-span summary), then stop. Set `false` to emit one JSON per detected event. |
| `enable_peak_detection` | `false` | Peak-finder mode is off. |
| `peak_threshold` / `peak_consecutive_slices` | `0.5` / `5` | (Inactive while `enable_peak_detection: false`.) |
| `run_features` | `true` | Compute the full feature vector (spectral, temporal, mel-band, harmonic comb, …) for each candidate. |
| `feature_freq_min_hz` / `_max_hz` | `400` / `3000` | Feature-extraction frequency window. |
| `tp_model_bundle_path` | absolute `.joblib` path | **Optional** trained TP/FP classifier (scikit-learn). If present, every candidate is scored; the file's `ProbTP` is its output. **See "What Joe needs to change" below.** |
| `tp_model_threshold` | `0.60` | Candidates with `ProbTP < 0.60` are dropped from the JSON (unless you pass `--emit-summary-json-despite-tp-threshold` to the CLI). |

### `templates_drones_2temps.npz`

Compressed NumPy archive (`np.savez_compressed`) holding the drone template
patches that the spectrogram is cross-correlated against. Loaded via
`template_bank_io.load_template_bank`. **Required.** Not human-readable —
treat as a binary asset.

---

## Validation files (`00_VALIDATION/`)

Reference input + expected output for sanity-checking the install.

| File | Purpose |
|---|---|
| `SH.SH012.Scell.20260421_162935.json` | Metadata sidecar for the first source chunk. |
| `SH.SH012.Scell.20260421_162939.json` | Metadata sidecar for the second source chunk. |
| `SH.SH012.Scell.20260421_162935__SH.SH012.Scell.20260421_162939_stitched.wav` | Input audio (two 8 s chunks stitched). This is the `--wav` argument in the wrapper. |
| `..._stitched_ganon_v4.json` | **Reference detection result.** What a known-good run produces (1 detection, 720–3424 Hz, correlation ~0.597, ProbTP 0.73). Use this to verify your install. |

After running the wrapper, the new output appears in `summary_detections_test99/`.
Detection values (`Correlation`, `MaxFreq`, `MinFreq`, the `Features` block,
and `ProbTP`) should match the reference to 2–3 decimals. Span/timestamp
fields will differ because `stop_after_first_summary_json: true` writes a
single full-WAV-span summary instead of per-event spans — that's expected.

---

## Output JSON format

Each file in `summary_detections_test99/` looks like:

```json
{
  "StartTime": "1970-01-01T00:00:00+00:00",
  "EndTime":   "1970-01-01T00:00:08.192000+00:00",
  "MaxFreq": 3424.0,
  "MinFreq": 724.0,
  "Correlation": 0.566,
  "Platform": "drone",
  "Station": "unknown_station",
  "Network": "",
  "Channel": "",
  "Features": { "...": "see drone_8.2WAV.json -> run_features" },
  "ProbTP": 0.73
}
```

Fields:

- `StartTime` / `EndTime` — UTC span the detection covers. Parsed from the
  WAV filename if it matches `network.station.channel.YYYYMMDD_HHMMSS.wav`;
  otherwise falls back to epoch (`1970-01-01T00:00:00Z`).
- `MaxFreq` / `MinFreq` — frequency extent of the candidate (Hz).
- `Correlation` — peak normalized cross-correlation against the best
  matching template.
- `Platform` — emitter class implied by the template bank (`drone`).
- `Station` / `Network` / `Channel` — parsed from the WAV filename (`SH012`,
  `SH`, `Scell` for properly named inputs). Blank if the filename can't be
  parsed.
- `Features` — full feature vector used by the TP model (spectral shape,
  envelope modulation, mel-band energies, signal statistics, etc.).
- `ProbTP` — TP-model probability (only present when the model gate ran).

---

## CLI reference (what the wrapper actually does)

`wrapper_ganon_cli.bash` is equivalent to:

```bash
python ganon_cli_v4.py \
  --wav             ./00_VALIDATION/SH.SH012.Scell.20260421_162935__SH.SH012.Scell.20260421_162939_stitched.wav \
  --template-bank   ./templates_drones_2temps.npz \
  --detection-config ./drone_8.2WAV.json \
  --config          ./ganon_config_8.2s.json \
  --output-dir      ./summary_detections_test99 \
  --module-root     .
```

Useful additional flags (see `python ganon_cli_v4.py --help` for the full
list):

| Flag | Purpose |
|---|---|
| `--roi-start-utc` / `--roi-end-utc` | Restrict detection to a sub-window of the WAV. |
| `--max-workers N` | Parallelism (0 = auto). |
| `--max-detections-per-template 500` | Cap per-template detection count. |
| `--verbose` | Pipeline-level logging. |
| `--detection-verbose` | Per-detection / TP-model diagnostics on stderr. |
| `--emit-summary-json-despite-tp-threshold` | Write JSON even when the TP gate would drop the candidate (useful for debugging the threshold). |
| `--save-combined-wav PATH` | Debug: write the post-processing combined WAV. |
| `--save-combined-spectrogram-npz PATH` | Debug: dump the spectrogram NPZ. |
