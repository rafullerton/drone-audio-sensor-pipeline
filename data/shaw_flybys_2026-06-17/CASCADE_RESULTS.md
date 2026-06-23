# GANON cascade vs known flybys — 2026-06-17 (stage1=0.98 / stage2=0.00)

Ran the **ganon-v6p cascade** with the **original strict gate** over the three
flyby clips and compared firings to the 14 known flyby windows.

- Backend: `validator/ganon_v4_pkg` `GanonDetector` (warm, in-process)
- Detection config: `cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json`
  → `tp_model_stage1_threshold=0.98`, `tp_model_stage2_threshold=0.00`
- Templates: `templates_shaw_drones_2temps.npz` (the 2 Shaw templates)
- Chunking: 5 s grid (`*.cascade.jsonl`, your `{ver,chunk,off_s,fired,corr,ProbTPStage1,ProbTPStage2}` format); the original 8.2 s chunking was also run for sensitivity.
- Reproduce: `run_cascade.py` (per-chunk), `run_cascade_perflyby.py` (per flyby).

## Result: 0 / 14 flybys detected

Every one of the **34 (flyby × sensor)** pairs produced **no correlation candidate**
(`corr=0`), even when fed the flyby's real audio with ±5 s of context:

| flyby (UTC) | max alt | SH096 | SH081 | SH099 |
|-------------|--------:|:-----:|:-----:|:-----:|
| 15:18:40 | 51 ft | — | (no audio) | (no audio) |
| 16:11:44 | 152 ft | — | (no audio) | (no audio) |
| 16:18:09 | 155 ft | — | (no audio) | (no audio) |
| 16:23:14 | 61 ft | — | (no audio) | (no audio) |
| 17:55:28 | 54 ft | — | — | — |
| 17:56:57 | 55 ft | — | — | — |
| 17:58:05 | 49 ft | — | — | — |
| 18:00:09 | 50 ft | — | — | — |
| 18:02:49 | 54 ft | — | — | — |
| 18:04:09 | 104 ft | — | — | — |
| 18:06:56 | 60 ft | — | — | — |
| 18:52:09 | 35 ft | — | — | — |
| 18:52:37 | 52 ft | — | — | — |
| 18:53:31 | 103 ft | — | — | — |

`—` = no candidate (corr=0, `fired=false`). Full per-pair data in `per_flyby_cascade.json`.

## The only candidate anywhere = 1 false positive

A full-clip scan at the original 8.2 s chunking produced exactly **one** candidate
across all three clips:

- **SH096**, off=12645 s (≈ **18:44:25Z**), `corr=0.536`, `ProbTPStage1=0.9987`
  (passes 0.98), `ProbTPStage2=0.0099` → it **would confirm**.
- But it is **645 s (10.7 min) from the nearest flyby** (18:52:09) → a **false positive**.

The 5 s grid produced **zero** candidates anywhere (it's less sensitive than 8.2 s).

## The runner is validated (so the zero is real)

Same code/config/templates on the package's own 10-min Shaw example
`SH.SH090.Scell.20260402_162000.10min.wav` (a real drone) fires cleanly:
**7 candidates** at 8.2 s (3 at 5 s), `corr` 0.61–0.79, **`ProbTPStage1` ≈ 0.99**,
`ProbTPStage2` ≈ 0.99. So the cascade + 0.98 gate work; the dataset's silence is not a bug.

## Interpretation

- **The failure is at the correlation stage, before the TP gate.** `corr=0` means no
  template peak ever formed, so `ProbTPStage1/2` were never computed. The 0.98 vs 0.5
  stage-1 threshold is therefore **irrelevant for these flybys** — lowering it changes
  nothing (same root cause as BLANTONS-002: drones that don't correlate never reach stage1).
- **The drones are too faint / not covered by the 2 Shaw templates.** RMS inside the
  flyby windows is ~20 vs ~17 for the bed (~3 dB) — at the noise floor.
- Contrast with SH090, where a real, well-matched drone gives `corr`≈0.6–0.8 and
  `stage1`≈0.99. Nothing on these recordings comes close.

> Note on the seed example: the lines you provided (`corr` 0.5–0.6 with **low**
> `ProbTPStage1` 0.02–0.49) look like marginal candidates from other audio (or
> resemble SH090's correlation magnitudes) — they are **not reproduced** on these
> three sensor recordings, which yield no peaks at all.

## Caveat — geography

The flight log's coordinates (~28.16, −80.66 = **Cape Canaveral, FL**) don't obviously
match `ARGOS-SHAW-*` sensors. If these sensors aren't co-located with the flight, their
audio simply doesn't contain this drone — which fully explains 0/14. **Confirm the three
sensors actually recorded these flights** before treating this as a recall result.

## Files
- `argos-shaw-sh096.cascade.jsonl`, `…sh081…`, `…sh099…` — per-chunk (5 s) output, your format
- `per_flyby_cascade.json` — per (flyby, sensor) comparison
- `cascade_run_summary.json` — fired counts per clip
- `run_cascade.py`, `run_cascade_perflyby.py` — reproducible runners
