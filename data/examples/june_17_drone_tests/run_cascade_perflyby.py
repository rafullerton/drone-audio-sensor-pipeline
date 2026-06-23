#!/usr/bin/env python3
"""Per-flyby cascade check: feed each known flyby's actual audio window (with real
+/-5 s context, not zero padding) through the ganon-v6p cascade (stage1=0.98 /
stage2=0.00) and record the best candidate. This is the "compare to known flybys"
artifact: for every (flyby, covering sensor) it answers fired? corr? stage1/2?
"""
from __future__ import annotations
import json, os, subprocess, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
PKG = os.path.join(REPO, "validator", "ganon_v4_pkg")
sys.path.insert(0, PKG)
SR = 8000
MARGIN = 5.0


def read_seg(path, a, b):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{b-a:.3f}",
                          "-i", path, "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
                         capture_output=True).stdout
    return np.frombuffer(raw, np.int16)


def main():
    from ganon_cli_v4 import GanonDetector
    det = GanonDetector(
        config=os.path.join(PKG, "ganon_config_8.2s.json"),
        detection_config=os.path.join(PKG, "cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json"),
        template_bank=os.path.join(PKG, "templates_shaw_drones_2temps.npz"),
        module_root=PKG)
    g = json.load(open(os.path.join(HERE, "ground_truth.json")))
    rows = []
    for sensor, sv in g["sensors"].items():
        slug = sv["file"][:-5]
        for f in sv["flybys"]:
            a = max(0.0, f["off_start_s"] - MARGIN)
            b = f["off_end_s"] + MARGIN
            seg = read_seg(os.path.join(HERE, f"{slug}.flac"), a, b)
            r = det.detect(seg, SR)
            cands = r.get("candidates") or []
            best = max(cands, key=lambda c: c.correlation) if cands else None
            rows.append({
                "sensor": sensor, "flyby_utc": f["start"], "max_alt_ft": f["max_alt_ft"],
                "fired": bool(r.get("fired")),
                "corr": round(float(r.get("correlation") or 0.0), 4),
                "ProbTPStage1": (round(float(best.prob_tp_stage1), 6)
                                 if best is not None and best.prob_tp_stage1 is not None else None),
                "ProbTPStage2": (round(float(best.prob_tp_stage2), 6)
                                 if best is not None and best.prob_tp_stage2 is not None else None),
                "confirmed_at_098": bool(best is not None and best.prob_tp_stage1 is not None
                                         and best.prob_tp_stage1 >= 0.98),
            })
            print(f"{sensor} {f['start']} alt={f['max_alt_ft']}ft -> fired={rows[-1]['fired']} "
                  f"corr={rows[-1]['corr']} s1={rows[-1]['ProbTPStage1']}", flush=True)
    json.dump(rows, open(os.path.join(HERE, "per_flyby_cascade.json"), "w"), indent=2)
    nf = sum(1 for r in rows if r["fired"])
    nc = sum(1 for r in rows if r["confirmed_at_098"])
    print(f"\n{len(rows)} (flyby,sensor) pairs: {nf} produced a candidate, {nc} confirmed at stage1>=0.98")


if __name__ == "__main__":
    main()
