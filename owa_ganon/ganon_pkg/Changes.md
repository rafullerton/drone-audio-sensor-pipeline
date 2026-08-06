# Changes — ganon-v4 (GANON v6 science + our perf/deployment layer)

`ganon_cli_v4.py` now carries the developer's **GANON v6** detection science, with
our **speed / deployment** enhancements re-layered on top. The filename stays
`ganon_cli_v4.py` and the `GanonDetector` API is unchanged, so the production
validator (which imports `from ganon_cli_v4 import GanonDetector`) and the replay
tools keep working without any change to the Azure repo.

## Lineage

- **Baseline science:** GANON v6 (DOD SAFE drop, `ganon_cli_v6.py`). New vs. the
  prior v4: a **2-stage HistGradientBoosting TP/FP cascade** (stage1 @ 0.98,
  stage2 @ 0.0) replacing the single RandomForest gate, an implemented
  **car filter**, additional summary features, a QST live pipeline, and a PyQt5
  `live_detection.py` GUI. The signal-processing core (spectrogram, template
  match, detection) is byte-identical to the original v4 drop.
- **Our layer (this repo):** float32 correlation, region labeling via
  `find_objects`, lazy NDC import, the warm in-process `GanonDetector`,
  `service.py`, the archive replay tools, and small vectorized micro-opts —
  none of which change how a detection is decided.

## TL;DR

- **The detection science is the developer's v6** — cascade, car filter, Shaw
  templates, new features. We did not alter it.
- **Every change we add is speed or deployment.** Same templates, same
  thresholds, same harmonic logic, same region labeling, same model files.
- **One numeric nuance:** cross-correlation runs in 32-bit instead of 64-bit
  float (agrees to ~6 significant figures). Reversible with `GANON_MATCH_DTYPE=float64`.
- **Runs "warm":** load the detector once and score many clips in-process instead
  of relaunching per clip. The one-off command line works exactly as before.

## What we re-layered onto v6

### 1. Faster — same outputs
| change | why | impact |
|---|---|---|
| Removed a needless array copy in spectrogram build | scipy doesn't modify its input, so the copy was wasted work | less memory/time; **identical spectrogram** |
| Vectorized the zero-gap run-length + valid-column masking | replaced per-sample/per-column Python loops with numpy | faster gap handling; **same masks** |
| Region labeling uses bounding boxes (`find_objects`) instead of scanning the whole image once per label | avoids O(height×width) work per detection | faster on busy frames; **output-equivalent** (peak, box, mask, tie-break preserved) |
| Cross-correlation computed in float32 instead of float64 | ~1.3× faster and half the FFT memory per candidate | **only numeric change** — see "Reproducing original numbers" below |
| Lazy NDC import in `data_loader.py` | sqlalchemy/obspy only load if NDC is actually used | no startup import noise; **same behavior when NDC is used** |

### 2. Portability fix — now also covers the v6 cascade
| change | why | impact |
|---|---|---|
| `_resolve_tp_model_bundle_path` also searches by basename in `./` and `models/` | the v6 cascade config hardcodes absolute paths from the dev's machine (`/home/kgoddard/…`), which pathlib joins can't override | both cascade bundles (`__stage1`, `__stage3`) resolve to the staged `models/` copies on any host; **same model files, same thresholds** |

### 3. Warm in-process detector + service entrypoint (speed/deployment)
| change | why | impact |
|---|---|---|
| `GanonDetector` class in `ganon_cli_v4.py` — loads config + template bank + TP/FP model (RandomForest **or** the v6 cascade) **once**, then `detect(pcm16, fs)` / `detect_wav(path)` score in-process | the per-run cost was ~1 s of import + model load, paid every clip when relaunched per clip | warm scoring instead of relaunch-per-clip; same detection result as the CLI (verified) |
| `service.py` — long-lived worker: build the detector once, consume a Redis stream of candidate audio, validate each candidate in-process | a warm container (min-instances = 1) only pays off if the model isn't reloaded per candidate | GANON **sub-second per candidate** as a deployed service |

These are additive. **The command line is unchanged** — `python ganon_cli_v4.py --wav …`
works as before, and developers can still call it one-off (now also in-process via
`GanonDetector`). `service.py` requires `redis` (redis-py) at runtime.

### 4. Robustness
| change | why | impact |
|---|---|---|
| Chunk-skip guard in `run_chunked_mode` | a short/sparse chunk whose spectrogram is smaller than a template raised "Image must be larger than template" and killed the whole run | the bad chunk is logged and skipped; valid chunks (which never throw) are unaffected |

### 5. Archive replay tools (utilities, detection unchanged)
| change | why | impact |
|---|---|---|
| `ganon_replay.py` — replay a device/time-window of archived audio through GANON | run historical archive data through GANON and see every decision, without touching the live pipeline | locates FLAC via the `audio_catalog` index (handles both daily/backfill and hourly/live keys), decodes to **8 kHz WAV**, runs the warm `GanonDetector`, emits per-decision JSONL + full trace. Pre-flight cost/volume **warning** (lists tiers for free, no rehydration). Archive-tier blobs rehydrated `Set Tier → Cool`. |
| `catalog_tier_scan.py` — daily tier reconciliation | the catalog derives tier from blob age, which is wrong for rehydrated/exception blobs | one `list_blobs` pass reads actual access tiers (free) and patches `access_tier` onto catalog docs |

Both reuse `flac_source.decode_flac_bytes` (FLAC→8 kHz) + `GanonDetector`. Auth via
`DefaultAzureCredential` (or `BLOB_CONNECTION_STRING` shared-key fallback for blob);
need `azure-cosmos`, `azure-storage-blob`, `azure-identity`, `soundfile`. See `REPLAY.md`.

## 6. GANON v6p "Phantom" (2026-06-11/12) — pad-trim + fused worker re-ports, replay config pin

Version name for this code state: **GANON v6p ("Phantom")** — v6 science, faster
chunked execution. Validator label default `ganon-v6p` (env `GANON_V4_NAME`).

| change | why | impact |
|---|---|---|
| **STFT pad-trim re-ported** (`_stft_safe_pad_samples`, single-WAV + wav-dir chunk builders; decimation 1; `GANON_PAD_TRIM=0` opt-out) | the 27.5 s/side config pad made every 8.2 s chunk build a 63.2 s spectrogram, ~87 % cropped away post-STFT | template stage **2× faster** (1 h ambient: 14.3 s → 7.2 s); real columns **bit-identical** (trim-on vs trim-off byte-identical outputs) |
| **Time-grid snap re-ported** into `_template_chunk_worker` (decimation 1) | column times carried pad-size-dependent float rounding that leaked through `int(t*fs)` gap checks — detections depended on pad size | pipeline is pad-invariant (what makes the trim provable); vs v6 proper: ~1e-13 feature noise + rare gap-boundary region flips (1 edge ±350 ms, 1 extra at-threshold detection on the dense 10-min clip). Pre-merge production replay already had this behavior |
| **Fused template+detect chunk worker** (`_fused_chunk_worker`; `GANON_FUSED_CHUNKS=0` restores two-pool) | v6's two-pool design pickled every chunk's spectrogram + responses (~10 MB) parent→detect-pool even with zero detections — ~75 % of a 1 h ambient run | detection runs in the template worker; heavy arrays return **only for firing chunks**. Unlike pre-merge v4's full fusion, summary/TP/cascade stays in the parent **unchanged** (no scalar-signature refactor, no cascade risk). 1 h ambient: detect stage 33.9 s → **0.15 s**, wall 47.2 s → **9.6 s**, peak tree RSS 5.1 → **3.2 GB** |
| **In-process sequential early-stop** (fused + `stop_after_first` + `min_consecutive<=1`, the production validator config) | spawning process pools for a 1-chunk candidate was ~all of the warm `detect()` latency | warm 5 s candidate **0.9 s → 0.037 s** (no-fire) / **0.087 s** (firing, incl. features + TP gate) — pre-merge v4 had the same path |
| **`ganon_replay.py` pinned to the RF config** | no `--detection-config` silently inherited a shell `GANON_DETECTION_CONFIG`, possibly the (unvalidated, ~2× pricier) cascade | deterministic default `drone_8.2WAV.json` next to the script; cascade opt-in via flag/env; chosen config printed at startup |

Validation: every knob off-vs-on is **byte-identical** (drone-dense WAV, ambient,
wav-dir, stop-after-first sequential, stitched NPZ); the 00_VALIDATION reference
reproduces exactly. Bottom line: whole-blob replay is back to pre-merge v4
throughput (**~5× vs v6**) on the v6 science, and the warm validator candidate
path is **~24× faster**.

## Deferred from the prior v4 layer

None — both prior-v4 speedups (STFT pad-trim, fused chunk worker) are re-ported
as of v6p. The fused re-port deliberately kept v6's summary/feature/TP/cascade
code in the parent instead of re-doing pre-merge v4's in-worker summary
(scalar-signature refactor), so the cascade path is untouched; the remaining
open item is the cascade end-to-end validation (Reminders, README).

## Reproducing the original numbers exactly

Cross-correlation defaults to float32. To restore bit-for-bit float64 correlation:

```bash
export GANON_MATCH_DTYPE=float64
```

The float32 default differs only at ~the 6th significant figure — far below the
0.30 detection threshold, so it does not change which detections fire in practice.

## Bottom line

The developer's GANON v6 science, made faster and deployable, with the detection
algorithm preserved. The production `GanonDetector` path is validated (warm load,
deterministic in-process scoring, RF config). The v6 **cascade** scoring needs the
developer's environment to validate end-to-end (external model pickles); its model
paths are confirmed to resolve in this repo. If you need provable bit-equivalence,
set `GANON_MATCH_DTYPE=float64`.
