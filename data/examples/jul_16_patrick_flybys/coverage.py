#!/usr/bin/env python3
"""Time-COVERAGE of PATRICK-007's flybys, not detection counts.

A confirmed detection at burst time t "covers" the 5 s detection window plus the
suppression window that follows — [t, t + 5 + supp] — because during suppression
we're confident the drone is still present and deliberately don't re-fire.
Coverage = union of those intervals, clipped to the flyby, / flyby duration.

Production fidelity: suppression opens on the AE (detector) fire; a detection
lands only if GANON confirms that burst. A WASTED AE-fire (GANON rejects) opens
suppression (blocking) but contributes NO coverage -> that's where gaps come from.
Non-AE: GANON is the detector, so every fire both covers and suppresses.
"""
import json, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
import sys as _sys
_cache = f"{HERE}/_p7_per_burst.json"
if "--cache" in _sys.argv:
    _i=_sys.argv.index("--cache"); _cache=os.path.join(HERE,_sys.argv[_i+1]); del _sys.argv[_i:_i+2]
data = json.load(open(_cache))
BURST = 5.0


def union_len(iv):
    if not iv:
        return 0.0
    iv = sorted(iv)
    tot = 0.0; cs, ce = iv[0]
    for s, e in iv[1:]:
        if s <= ce:
            ce = max(ce, e)
        else:
            tot += ce - cs; cs, ce = s, e
    return tot + (ce - cs)


def coverage(ae_thresh, supp, non_ae=False):
    cov_s = dur_s = 0.0
    per = []
    for w in data:
        dur = len(w["bursts"]) * BURST
        supp_until = -1.0
        iv = []
        for b in w["bursts"]:
            t = b["i"] * BURST
            if t < supp_until:
                continue
            if non_ae:
                if b["fired"]:
                    supp_until = t + supp
                    iv.append((t, min(dur, t + BURST + supp)))
            else:
                if b["ae"] < ae_thresh:
                    continue
                supp_until = t + supp                       # AE fire -> suppress
                if b["fired"]:                              # GANON confirms -> covers
                    iv.append((t, min(dur, t + BURST + supp)))
        c = union_len(iv)
        cov_s += c; dur_s += dur
        per.append((w["flyby"], w["alt"], 100 * c / dur if dur else 0))
    return cov_s, dur_s, per


def main():
    supps = [float(a) for a in sys.argv[1:]] or [30, 10, 5]
    configs = [("Non-AE (GANON detector)", None, True),
               ("AE=0.1 -> GANON", 0.1, False),
               ("AE=0.3 -> GANON", 0.3, False),
               ("AE=0.5 -> GANON (deployed)", 0.5, False)]
    print("PATRICK-007 — % of drone-present TIME covered (detection + suppression shadow)\n")
    print(f"{'config':26s}" + "".join(f"supp={s:g}s".rjust(11) for s in supps))
    print("-" * (26 + 11 * len(supps)))
    for label, T, non_ae in configs:
        cells = []
        for s in supps:
            cov, dur, _ = coverage(T, s, non_ae)
            cells.append(f"{100*cov/dur:.0f}%".rjust(11))
        print(f"{label:26s}" + "".join(cells))
    print("-" * (26 + 11 * len(supps)))
    print(f"\n(total drone-present time across the 6 flybys: "
          f"{sum(len(w['bursts'])*BURST for w in data)/60:.0f} min)")
    # per-flyby breakdown for the deployed vs applied config
    print("\nper-flyby coverage — deployed (AE0.5/30s)  vs  applied (AE0.1/5s):")
    _, _, dep = coverage(0.5, 30)
    _, _, app = coverage(0.1, 5)
    for (fb, alt, cd), (_, _, ca) in zip(dep, app):
        print(f"  {fb} {alt:3d}ft   deployed {cd:3.0f}%   ->   applied {ca:3.0f}%")


if __name__ == "__main__":
    main()
