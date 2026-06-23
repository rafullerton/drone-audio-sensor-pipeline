# Four detectors vs the known flybys — 2026-06-17

Each detector was run over all three sensor clips on a 5 s chunk grid, **separate
output per detector**, then compared to the 14 known flyby windows (±5 s).

| detector | output | gate | model |
|----------|--------|------|-------|
| GANON cascade | `*.cascade.jsonl` | stage1≥0.98 / stage2≥0.00 | HGB cascade + 2 Shaw templates |
| GANON + RF | `*.ganon_rf.jsonl` | ProbTP≥0.6 | RandomForest + 2 Shaw templates |
| Kilo Lani v9 | `*.kilo.jsonl` | mean window prob ≥0.55 | spectrogram CNN |
| Angels Envy | `*.ae.jsonl` | drone_score ≥0.50 | YAMNet + binary head |

(Per-flyby rollups: `{cascade…}` / `ganon_rf_perflyby.json` / `kilo_perflyby.json` /
`ae_perflyby.json`; combined: `detector_comparison.json`.)

## Headline

| detector | flyby recall (×sensor) | unique flybys | out-of-window FPs |
|----------|:---------------------:|:-------------:|:-----------------:|
| GANON cascade (0.98) | 0 / 34 (0%) | 0 / 14 | 0 |
| GANON + RandomForest (0.6) | 1 / 34 (3%) | 1 / 14 | 1 chunk (0.02%) |
| Kilo Lani v9 (0.55) | 0 / 34 (0%) | 0 / 14 | 4 chunks (0.09%) |
| **Angels Envy (0.50)** | **29 / 34 (85%)** | **13 / 14** | **823 chunks (19.1%)** |

## What it shows — a clean precision/recall split

- **The correlation/spectral matchers (GANON cascade, GANON-RF, Kilo) detect almost
  nothing here.** They need a template/spectral match the faint flyby drones never
  produce — `corr=0`, so the TP gate (0.98 vs 0.6) and Kilo's CNN never get a real
  signal to score. Their handful of fires are out-of-window false positives.
- **Angels Envy (YAMNet) is the only detector with real recall — 13 of 14 flybys**
  (and 29/34 sensor-pairs) — because YAMNet responds to the broadband drone signature
  without needing a template. **But it fires on ~19% of all non-flyby chunks** — the
  well-known YAMNet "bed" false-positive flood.

This is exactly the production pipeline's tension: **AE is the sensitive first pass;
GANON/Kilo are the precise validators that cut AE's ~19% FP.** On these recordings the
validators cut *everything* — including the 13/14 real (faint) flybys AE caught — which
is why the end-to-end pipeline confirms ~0. Same conclusion as BLANTONS-002: the
flybys die at the correlation/spectral stage, not at any probability threshold.

## Angels Envy per sensor

| sensor | flybys covered | AE recall | AE chunks fired |
|--------|:--------------:|:---------:|:---------------:|
| SH096 | 14 | **13 / 14** | 411 / 2753 (15%) |
| SH081 | 10 | **10 / 10** | 421 / 974 (43%) |
| SH099 | 10 | 6 / 10 | 116 / 974 (12%) |

SH081 fires hardest (43% of chunks) — loudest bed and best recall; SH099 is the
quietest (only 6/10 flybys, fewest fires). Across sensors AE misses only **1 of the
14 distinct flybys**.

## Caveats

- **AE's 85% "recall" rides on a 19% FP rate.** With nearly 1-in-5 chunks firing, some
  in-window hits are partly the same broadband FP firing everywhere. Treat AE here as
  "sensitive but noisy," not "accurate."
- **Geography still open.** Flight log coordinates (~28.16, −80.66 = Cape Canaveral FL)
  vs `ARGOS-SHAW-*` sensors. If the sensors aren't co-located with the flight, AE may be
  firing on unrelated ambient and the GANON/Kilo zeros are simply "no drone present."
  Confirm sensor locations before reading these as recall numbers.
- Runners validated on the package's SH090 drone clip (AE 0.885, Kilo 0.648, GANON
  corr~0.6–0.8 / stage1~0.99) — all four fire correctly on a real, well-matched drone.

## Reproduce
```
# GANON cascade + RF (ganon-v4 venv)
.../ganon-v4/.venv-cli/bin/python run_cascade.py
.../ganon-v4/.venv-cli/bin/python run_ganon_rf.py
# AE + Kilo (TF venv)
.../yamnet-drone-detector/.venv/bin/python run_ae_kilo.py
# rollup
.../yamnet-drone-detector/.venv/bin/python analyze_detectors.py
```
