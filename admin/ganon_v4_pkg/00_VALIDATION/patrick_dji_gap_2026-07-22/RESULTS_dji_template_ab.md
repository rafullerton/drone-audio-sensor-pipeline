# DJI template A/B — result: template addition does NOT fix the Patrick gap (2026-07-22)

Detector-chat follow-up to README "Ask" #1. **9 template variants tested** on the
70/70 held-out set (same harness methodology: warm GanonDetector, float64,
per-burst): the round-1 texture crops, round-2 time-invariant shapes, and the
Shaw baseline. Full per-burst records in `_ab_results.json`; drivers:
`_ab_dji_templates.py`, `_round2_invariant.py`; cutters: `_cut_dji_templates.py`.
Banks written to `../../` (`templates_drones_dji*.npz`; `templates_drones_dji.npz`
= shaw 2 + comb-bar pair, wired to the harness's commented A/B line).

| bank (at prod knobs) | recall | FP |
|---|---|---|
| shaw baseline | 0 % | 0 % |
| texture crops (cluster8/10, ridge8, wide8) | 0 % | 0 % |
| comb bars (real DJI harmonic-stack profile, time-invariant) | 0 % | 0 % |
| thick flats 60/100 Hz (wobble-tolerant synthetic) | 0 % | 0 % |
| comb-bar pair @ hreq 6 / hreq 4 | 0 % | 0 % |
| comb-bar pair, open gate (dur 0.05, hreq 1, TP off) | 41 %* | **99 %** |

\* recall counts non-car-classified; see below.

## Why (two findings)

**1. Texture templates can't survive `min_duration`.** DJI ridges wobble
(a 4 Hz row holds only 10–27 % of columns), so a literal spectrogram crop
decorrelates within a few columns — NCC spikes ~0.1 s wide. `min_duration`
measures the *correlation-region* bbox, so 0.45 s is unreachable. (Shaw
templates only produce long regions because a flat ridge is time-translation
invariant.) Even donor bursts fail self-match at prod knobs.

**2. The deeper wall: no separability in GANON's representation.** Open-gate
diagnostic (comb-bar pair): 68/70 pos and 69/70 neg fire, with **identical**
distributions — corr deciles pos `0.43/0.45/0.46/0.48/0.50` vs neg
`0.44/0.45/0.46/0.48/0.51`; span medians 4.5 s both; in-band region count
(nraw) median 15 vs 16. An exhaustive operating-point scan over
(corr ≥ C, span ≥ S, nraw ≥ N, car-reject) found **no point** with recall ≥ 21 %
at FP ≤ 14 %. The whitened-dB + NCC + region-geometry front end does not
carry the information AE uses at Patrick's DJI SNR / road-noise floor. This is
a representation limit, not a missing pattern — no template cut from this data
can fix it.

## README Asks #2 and #3

- **hreq ≤ 6 for the quad path: no.** With matched templates the in-band count
  is ~15 for *both* classes (zero discrimination), and with Shaw templates
  nothing reaches the count gate anyway (recall stays 0 % at hreq 4/2). Lowering
  it buys no DJI recall and only weakens the Shaw path.
- **Widen the car_filter: no — it's already over-firing.** 39/68 fired DJI
  positives were classified `car` (57 %); Patrick's road bed puts 100–200 Hz
  detections under everything. Widening the band would mislabel more real
  drones. (Separately: in prod, `Platform=car` doesn't gate confirms at all —
  it only relabels the JSON — so "strengthening" it as a filter would first
  require making it a gate.)

## Cross-dataset check (2026-07-22, follow-up)

**Other DJI ground-truth sets don't rescue the template approach — they
triangulate the diagnosis.**

- **Transfer test** (`_jul16_transfer.py`): templates cut from the *loudest*
  jul_16 P7 moments (114 ft passes, band-score 2.2–2.7 dB vs jul_22's ~1–2)
  — texture and comb variants from two moments — score **0/70 with zero
  fires** on this set. Even at 114 ft the DJI ridges wobble the same
  (persistence 17–28 %); louder, not cleaner. There is no sustained-ridge DJI
  signature in the Patrick data to cut.
- **june_17_drone_tests** (Shaw ENSCO sensors, DJI flybys) already found the
  identical failure a month earlier: GANON cascade **0/34**, probe showed
  drone matches at corr 0.12–0.18 for 0.2–0.5 s ("faint, weakly/non-sustained
  harmonic match"), AE 13/14 with a 19 % FP bed. Two sites, two sensor types,
  three datasets, ~13 template variants: same wall.
- **Where the other sets DO help — as the learned-stage-2 corpus:** jul_16
  (5 phones × 6 flybys + hours of road negatives, exact offsets), june_17
  (3 sensors × 14 flybys + 823 AE-FP chunks = ready-made hard negatives),
  jul_22 (this 70/70, cleanest eval), shaw_known_positives (regression guard
  so a DJI-tuned stage-2 doesn't break Shaw), quiet_room (indoor negatives).
  Label hygiene caveat from june_17 PROBE_FINDINGS: possible sensor-clock vs
  flight-log offset — anchor labels on AE-high consensus inside GT windows,
  not window edges alone.

## Recommendation

GANON cannot validate Patrick DJI with any template/knob combination on this
evidence. Endorse the README's interim (trust AE-high ≥ 0.9, or Patrick →
Thrifty-style direct publish), and for a real second-stage: a learned validator
on this exact 70/70 set — Kilo Lani is already a selectable backend
(`VALIDATOR_BACKEND=kilo`, tuned thr 0.55 mean-over-windows on phone ambient),
or retrain the HGB TP/FP stage with DJI positives. The bursts here are the
ready-made eval set for either.
