#!/usr/bin/env python3
"""Simulate the full AE->GANON->suppression cascade on PATRICK-007 at a given AE
threshold, exactly as production would run it:

  per 5 s burst, in time order:
    - skip if the device is inside its 30 s post-fire suppression window
    - AE gate: burst passes only if its Angels Envy score >= AE_THRESHOLD
    - a passed burst runs GANON on a 10 s window (>= the 8.2 s cascade needs),
      downsampled 16 kHz -> 8 kHz, with the DEPLOYED config (s1_0.5)
    - if GANON confirms -> a detection; open a 30 s suppression window

AE scores are read from _p7_ae_sweep.json (already computed with the deployed
Angels Envy head). Reports, per flyby: bursts, AE-passed (candidates), and
GANON-confirmed detections after suppression.

  cascade_sim.py 0.1        # AE threshold 0.1
  cascade_sim.py 0.5 0.1    # compare deployed 0.5 vs 0.1
"""
from __future__ import annotations
import json, os, subprocess, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "..", "..", "validator", "ganon_v4_pkg"))
sys.path.insert(0, PKG)
CLIP = os.path.join(HERE, "patrick-007.flac")
SR8 = 8000
BURST_S = 5.0
GANON_WIN_S = 10.0       # >= 8.2 s cascade window
SUPPRESS_S = 30.0        # deployed DETECTOR_SUPPRESSION_WINDOW_SECONDS


def ganon_window(off_s: float):
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{max(0.0, off_s):.3f}", "-t", f"{GANON_WIN_S:.3f}",
         "-i", CLIP, "-f", "s16le", "-ac", "1", "-ar", str(SR8), "-"],
        capture_output=True).stdout
    return np.frombuffer(raw, np.int16)


def main():
    global SUPPRESS_S
    argv = sys.argv[1:]
    if "--supp" in argv:
        i = argv.index("--supp")
        SUPPRESS_S = float(argv[i + 1])
        del argv[i:i + 2]
    thresholds = [float(a) for a in argv] or [0.1]
    print(f"(suppression window = {SUPPRESS_S:.0f}s)")
    ae = json.load(open(os.path.join(HERE, "_p7_ae_sweep.json")))
    gt = json.load(open(os.path.join(HERE, "ground_truth.json")))["devices"]["PATRICK-007"]
    off = {f["start"]: f for f in gt["flybys"]}

    from ganon_cli_v4 import GanonDetector
    det = GanonDetector(config=f"{PKG}/ganon_config_8.2s.json",
                        detection_config=f"{PKG}/cascade_shaw_drone_8.2WAV_s1_0.5.json",
                        template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)

    for T in thresholds:
        print(f"\n===== AE threshold {T}  (GANON = deployed s1_0.5) =====")
        print(f"{'flyby':10s}{'alt':>5s}{'bursts':>7s}{'cand(AE>=%.1f)'%T:>13s}{'detections':>12s}")
        print("-" * 52)
        tot_c = tot_d = 0
        for w in ae["per_flyby"]:
            scores = w["scores"]
            f = off[w["flyby"]]
            base = f["off_start_s"]
            cand = det_ct = 0
            supp_until = -1.0
            for i, s in enumerate(scores):
                t = i * BURST_S                       # seconds into the flyby
                if t < supp_until:
                    continue                          # suppressed
                if s < T:
                    continue                          # AE gate
                cand += 1
                pcm = ganon_window(base + t - BURST_S)  # burst + prior for >=8.2s
                if det.detect(pcm, SR8)["fired"]:
                    det_ct += 1
                    supp_until = t + SUPPRESS_S
            tot_c += cand; tot_d += det_ct
            print(f"{w['flyby']:10s}{w['alt']:4d}ft{len(scores):7d}{cand:13d}{det_ct:12d}")
        print("-" * 52)
        fired_windows = sum(1 for w in ae["per_flyby"]
                            if any(s >= T for s in w["scores"]))
        print(f"AE-passed candidates: {tot_c} | GANON detections: {tot_d} | "
              f"windows with a detection: (recall) {fired_windows}/6")


if __name__ == "__main__":
    main()
