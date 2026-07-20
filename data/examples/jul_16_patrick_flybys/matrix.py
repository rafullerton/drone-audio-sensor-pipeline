#!/usr/bin/env python3
"""From the cached per-burst results (_p7_per_burst.json), compute detections for
a matrix of (AE threshold, quad suppression) — instantly, no GANON re-runs.

Production fidelity: the SUPPRESSION window opens on the DETECTOR fire, and its
buffer is cleared, so at most one candidate per suppression window.
  - AE cascade: the detector is AE. A burst with ae >= T fires the gate (5 s
    burst >= min_seconds_over 5 s) -> candidate + suppress. GANON then confirms
    a subset -> detections.
  - Non-AE ("GANON as detector"): GANON is the detector. A GANON-fired burst ->
    detection + suppress.
"""
import json, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
import sys as _sys
_cache = f"{HERE}/_p7_per_burst.json"
if "--cache" in _sys.argv:
    _i=_sys.argv.index("--cache"); _cache=os.path.join(HERE,_sys.argv[_i+1]); del _sys.argv[_i:_i+2]
data = json.load(open(_cache))
BURST = 5.0


def run(ae_thresh, supp, non_ae=False):
    cand = det = 0
    windows_hit = 0
    for w in data:
        supp_until = -1.0
        w_det = 0
        for b in w["bursts"]:
            t = b["i"] * BURST
            if t < supp_until:
                continue
            if non_ae:                       # GANON is the detector
                if b["fired"]:
                    det += 1; w_det += 1; supp_until = t + supp
            else:                            # AE detector, GANON validator
                if b["ae"] < ae_thresh:
                    continue
                cand += 1; supp_until = t + supp
                if b["fired"]:
                    det += 1; w_det += 1
        windows_hit += w_det > 0
    return cand, det, windows_hit


def main():
    supps = [float(a) for a in sys.argv[1:]] or [30, 10, 5]
    print("PATRICK-007 — detections by (config x quad suppression)\n")
    print(f"{'config':22s}" + "".join(f"supp={s:g}s".rjust(12) for s in supps))
    print("-" * (22 + 12 * len(supps)))
    configs = [("Non-AE (GANON detector)", None, True),
               ("AE=0.1 -> GANON", 0.1, False),
               ("AE=0.3 -> GANON", 0.3, False),
               ("AE=0.5 -> GANON (deployed)", 0.5, False)]
    for label, T, non_ae in configs:
        cells = []
        for s in supps:
            c, d, wh = run(T, s, non_ae)
            cells.append(f"{d}det/{wh}wins".rjust(12))
        print(f"{label:22s}" + "".join(cells))
    print("-" * (22 + 12 * len(supps)))
    # candidate counts (GANON call load) per config, suppression-independent-ish
    print("\nGANON call load (candidates reaching GANON, at supp=deployed 30s):")
    for label, T, non_ae in configs:
        if non_ae:
            calls = sum(len(w["bursts"]) for w in data)   # every burst
            print(f"  {label:26s} ~{calls} calls (every burst)")
        else:
            c, d, wh = run(T, 30, non_ae)
            print(f"  {label:26s} {c} candidates")


if __name__ == "__main__":
    main()
