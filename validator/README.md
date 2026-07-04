# Validator — GANON v6p "Phantom" (cascade stage 2)

Confirms the detector's first pass. Consumes AE **candidates** from
`detection_candidates`, runs the **GANON v6p** template matcher + TP/FP gate on
the candidate audio, and publishes only **confirmed** detections to `detections`
(+ Cosmos, with per-origin TTL).

```
detection_candidates ─▶ validator (GANON v6p "Phantom") ──confirm──▶ detections + Cosmos ─▶ tak_publisher
```

**Why a separate service:** stage-2 scoring must not sit in the AE fast path. It
runs with bounded per-replica concurrency and scales out on replicas — AE's
throughput is never coupled to validator latency.

**Why GANON:** a genuinely **independent modality** (spectrogram template match
+ a RandomForest/HGB TP-FP gate), not a correlated CNN-on-CNN re-vote — it
cleanly rejects the phone-ambient audio that fools CNN validators.

## Backends

- **`ganon-v4`** (production; env name kept for compat — it runs the **v6p**
  package). The model code is **staged, not vendored**: `ganon_v4_pkg/` is
  gitignored and pulled from `jwehlen-cell/ganon-v4` by
  `scripts/stage_components.sh` — a fresh clone must run that before a real
  build. Detection config/bank via `VALIDATOR_GANON_V4_DET_CONFIG` /
  `VALIDATOR_GANON_V4_BANK`; display name via `VALIDATOR_GANON_V4_NAME`
  (**Phantom** on the prod path, **Specter** on the 16k branch). Note: the
  config reads the **`VALIDATOR_`** env prefix — bare `GANON_*` vars are
  silently ignored.
- **`kilo`** — Kilo Lani spectrogram CNN (staged from `jwehlen-cell/kilo-lani`);
  selectable alternate, more correlated with the detector.
- **`mock`** — autocorrelation harmonicity stand-in (no TensorFlow/GANON), for
  local dev.

**Two deployments share this codebase:** `drone-audio-validator` (Phantom,
reads `detection_candidates` → `detections`) and `drone-audio-validator-specter`
(Specter, reads `detection_candidates_16k` → `detections_specter`, kept off
`detections` so TAK never double-fires).

**10 s windows:** the pipeline prepends each device's previous contiguous burst
(`VALIDATOR_WINDOW_BURSTS=2`, gap-guarded) so GANON scores ~10 s — measured +6
clips recall on the 87 Shaw positives vs 5 s. Set `=1` to revert.

## Run locally (mock, no TensorFlow/GANON)

```bash
cd validator
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
PYTHONPATH=src python -m validator.main --redis-url redis://localhost:6379/0 --backend mock
```

## Layout
```
src/validator/
  config.py        env config (VALIDATOR_*)
  consumer.py      read candidates (audio + AE evidence)
  backends.py      backend factory (ganon-v4 / kilo / mock) + ValidationResult
  ganon_v4.py      GANON adapter (staged from ganon-v4; gitignored)
  kilo_validator.py  Kilo Lani CNN (staged from kilo-lani; gitignored)
  publisher.py     XADD confirmed detection (AE evidence + validator verdict)
  pipeline.py      bounded-concurrency validate -> confirm (+ 10 s window cache); main.py
ganon_v4_pkg/      staged GANON package (gitignored — scripts/stage_components.sh)
```
