#!/usr/bin/env python3
"""Sweep the Angels Envy (AE) threshold over PATRICK-007's flyby windows.

The deployed detector's AE is YAMNet -> mean-pool -> drone_classifier_binary.keras
(the exact head in yamnet-drone-detector), scored per 5 s burst @ 16 kHz. The gate
fires when >= MIN_SECONDS_OVER (5 s) of over-threshold bursts accumulate — i.e. one
5 s burst scoring >= threshold fires it. Deployed threshold = 0.5, RMS floor -120
(effectively off), so the AE gate IS this threshold.

For each flyby window we score its 5 s bursts and report which thresholds would
fire. GANON (Phantom) already confirms all 6 windows, so cascade recall at AE
threshold T = number of windows where AE fires at T.

Run with the yamnet-drone-detector venv (has TensorFlow + the head):
  /Users/.../yamnet-drone-detector/.venv/bin/python ae_sweep.py
"""
from __future__ import annotations
import json, os, subprocess, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
YDD = "/Users/josephwehlen/dev/yamnet-drone-detector"
sys.path.insert(0, YDD)
from drone_detector import DroneDetector

DEVICE = "PATRICK-007"
CLIP = os.path.join(HERE, "patrick-007.flac")
SR = 16000            # Angels Envy / YAMNet native rate (archive is 16 kHz)
BURST_S = 5.0
THRESHOLDS = [0.5, 0.4, 0.3, 0.2, 0.1]   # 0.5 = deployed
DEPLOYED = 0.5


def bursts(off0: float, off1: float):
    """Yield 5 s PCM bursts spanning [off0, off1] of the 16 kHz clip."""
    dur = off1 - off0
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{off0:.3f}", "-t", f"{dur:.3f}",
         "-i", CLIP, "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
        capture_output=True).stdout
    pcm = np.frombuffer(raw, np.int16)
    step = int(SR * BURST_S)
    for i in range(0, len(pcm), step):
        c = pcm[i:i + step]
        if len(c) >= step // 2:
            yield c


def main():
    gt = json.load(open(os.path.join(HERE, "ground_truth.json")))
    dev = gt["devices"][DEVICE]
    # threshold=0 so DroneDetector.detect never gates; we read raw confidence.
    det = DroneDetector(model_path=f"{YDD}/models/drone_classifier_binary.keras",
                        threshold=0.0)
    print(f"AE = Angels Envy (YAMNet + drone_classifier_binary.keras) @ {SR} Hz, "
          f"per {BURST_S:.0f}s burst — deployed threshold {DEPLOYED}\n")
    rows = []
    for f in dev["flybys"]:
        scores = [det.detect(b, SR)["confidence"] for b in bursts(f["off_start_s"], f["off_end_s"])]
        rows.append((f, scores))
    # per-window max + fire table
    hdr = "flyby      alt   nburst  max_score  " + "  ".join(f"T={t}" for t in THRESHOLDS)
    print(hdr); print("-" * len(hdr))
    fires = {t: 0 for t in THRESHOLDS}
    for f, scores in rows:
        mx = max(scores) if scores else 0.0
        cells = []
        for t in THRESHOLDS:
            n_over = sum(1 for s in scores if s >= t)
            fired = n_over * BURST_S >= 5.0     # >= min_seconds_over
            fires[t] += fired
            cells.append("FIRE" if fired else " -- ")
        print(f"{f['start']}  {f['max_alt_ft']:3d}ft  {len(scores):5d}   {mx:8.3f}   "
              + "  ".join(f"{c:4s}" for c in cells))
    print("-" * len(hdr))
    print("AE fires (=cascade recall, GANON confirms all 6):  "
          + "  ".join(f"T={t}:{fires[t]}/6" for t in THRESHOLDS))
    json.dump({"device": DEVICE, "thresholds": THRESHOLDS,
               "ae_fires": fires,
               "per_flyby": [{"flyby": f["start"], "alt": f["max_alt_ft"],
                              "scores": [round(s, 3) for s in sc]} for f, sc in rows]},
              open(os.path.join(HERE, "_p7_ae_sweep.json"), "w"), indent=2)


if __name__ == "__main__":
    main()
