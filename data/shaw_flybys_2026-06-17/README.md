# Shaw drone-flyby test dataset — 2026-06-17 (SH081 / SH096 / SH099)

Per-sensor audio from three Shaw sensors covering a set of drone flybys on
**2026-06-17**, for testing the detection/validation pipeline against real
sensor recordings with known drone-present windows.

## What's here
| file | sensor | clip start (UTC) | duration | flybys covered |
|------|--------|------------------|----------|----------------|
| `argos-shaw-sh096.flac` | ARGOS-SHAW-SH096 | 15:13:40Z | ~229 min | 14 / 14 |
| `argos-shaw-sh081.flac` | ARGOS-SHAW-SH081 | 17:38:54Z | ~81 min  | 10 / 14 |
| `argos-shaw-sh099.flac` | ARGOS-SHAW-SH099 | 17:38:54Z | ~81 min  | 10 / 14 |

All **8 kHz mono FLAC**. `ground_truth.json` has the flyby windows (UTC) plus,
per sensor, each covered flyby's **offset in that clip** (`off_start_s` /
`off_end_s`).

SH081 and SH099 only began recording ~17:39Z, so they miss the four flybys in
the 15:18–16:24Z range (those exist only on SH096).

## How it was built (`build_dataset.py`)
- **Flyby times** come from `~/Downloads/merged_output.xlsx` — a merged DJI flight
  telemetry log (several short flights on 2026-06-17). Airborne windows
  (`height_above_takeoff > 15 ft`) are treated as flybys → 14 windows.
- **Audio** comes from the Azure archive (`prod/ARGOS-SHAW-SH0XX/2026/06/17/HH.flac`).
- Per the operator, the timing isn't clean (5 s bursts overlap/gap by fractions
  of a second, so an hour's FLAC isn't a flat 3600 s), so we **don't crop tight**:
  one continuous clip per sensor spanning the **whole flyby block + 5 min on each
  side** (15:13:40 → 18:59:52Z), with individual flybys annotated.
- UTC→FLAC-offset is nonetheless **exact**: each hour's archive manifest lists
  every burst's `captured_ms` + `samples`, so an offset is the cumulative sample
  count before the burst at time T. (This is why a flyby's `off_start_s` is not
  simply `T − clip_start` — the burst stream compresses/expands vs wall-clock.)

Reproduce: `python build_dataset.py` (needs the xlsx + Azure key-auth; it
re-downloads the FLACs/manifests into `_raw/`).

## Caveats
- **Drones are faint.** Even the highest flyby (155 ft) sits only ~3 dB over the
  ambient bed at these sensors — long-range flybys near the noise floor. This is a
  deliberately hard recall test, not a clean-signal one.
- **Geography:** the flight log's lat/lon (~28.16, −80.66) is Cape Canaveral / FL,
  while the sensors are `ARGOS-SHAW-*`. Confirm these three are the sensors that
  actually recorded these flights before drawing recall conclusions.

## Layout
```
shaw_flybys_2026-06-17/
  argos-shaw-sh096.flac     # audio (git-ignored; rebuild via build_dataset.py)
  argos-shaw-sh081.flac
  argos-shaw-sh099.flac
  ground_truth.json         # flyby windows + per-sensor clip offsets
  build_dataset.py          # reproducible builder
  README.md
  _raw/                     # downloaded hour FLACs + manifests (git-ignored)
```
