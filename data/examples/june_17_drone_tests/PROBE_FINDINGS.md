# Why GANON misses these flybys — correlation probe (SH096 17:16Z)

A drone clearly visible in the QST spectrogram at **SH096 17:16Z** (see
`sh096_1716_mine.png`, my archive — it matches QST) does **not** fire the GANON
cascade. Probing that exact window explains why.

## Key facts
- **17:16Z is NOT in the flight log.** The DJI log shows the drone airborne
  16:11–16:24 and 17:55–18:07, nothing at 17:16. Yet the sensor clearly recorded a
  drone then → the flight log is incomplete **or** the phone-sensor clock is offset
  from GPS/true UTC (the "phones not getting time updates" hypothesis). If the clock
  is offset, the flyby windows I cut (flight-log UTC → sensor `captured_ms`) point at
  the wrong audio — which would also explain the 0/14 flyby result.
- The window is **very faint: rms 9–15** (~−67 to −71 dBFS), near the noise floor.

## What GANON actually does (verbose + peak_threshold=0.001)
- It **does compute correlation** — not zero. With the threshold dropped it finds
  thousands of peaks.
- The **high peaks (0.49–0.68) are full-band** (0–4000 Hz, full 8.2 s chunk) —
  broadband matches, i.e. the car/broadband-filter case, not a drone track.
- The **drone appears as narrowband peaks** at its harmonics (e.g. 952–980 Hz @0.18,
  1920 Hz @0.12, 324 Hz @0.12) and **1–3 harmonic matches per chunk** — so the
  harmonics *are* partially matched, but the correlation is **weak (~0.12–0.18 vs the
  0.5 gate)** and **short (0.2–0.5 s, rejected "by duration")**.
- Net: **0 candidates survive.** A real, well-matched drone (the package's SH090
  clip) instead gives sustained narrowband correlation up to 0.6–0.8.

## Conclusions
- **Not a v6p regression** — reverting all of v6p Phantom (STFT pad-trim + fused
  worker, → `7352cc1~1`) gives byte-identical 0 correlation on these windows.
- **Not a threshold/TP artifact** — even at peak/high/low = 0.001 nothing sustains.
- The miss is a **faint, weakly/​non-sustained harmonic match** against the 2 Shaw
  templates. Template-free AE (YAMNet) is the only detector that fires here
  (13/14 flybys, but ~19 % FP — see `DETECTORS_VS_FLYBYS.md`).

## Open follow-ups
1. **Clock drift:** measure any consistent offset between actual drone activity in
   the sensor audio and the flight-log flybys; re-cut the windows if there's a shift.
2. **Recover faint drones:** test relaxed correlation/duration gates (peak ~0.15,
   shorter min-duration) — trades recall against the broadband-FP load.

## Files
- `sh096_1716_mine.png`, `sh096_1717.png` — spectrograms of my archive at 17:16/17:17Z
- `_probe_1716.py` / `_probe_win.py` / `_probe_emit.py` — the probes (verbose +
  emit-despite-TP-threshold); `_lowthr.json` is the peak=0.001 config
- `_probe_v6p.log` / `_probe_baseline.log` — v6p vs pre-Phantom (both corr=0)
