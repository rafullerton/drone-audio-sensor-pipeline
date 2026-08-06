#!/usr/bin/env python3
"""A/B the DJI template banks on the 70/70 held-out set, with per-burst detail.

Same methodology as sweep_patrick_dji.py (warm GanonDetector, float64,
stop_after_first=False, drone_8.2WAV.json knobs) plus:
  - per-burst records (fired, platforms, best corr, max nraw, prob_tp)
  - recall excluding template-donor bursts (train/test hygiene)
  - a diagnostic pass at harmonic_requirement=1 to expose the nraw
    (in-band region count) distribution pos vs neg -> hreq recommendation
  - FP platform + freq extents -> car_filter recommendation
Writes _ab_results.json with everything.
"""
import os, sys, json, glob, io, contextlib
import numpy as np

os.environ.setdefault("GANON_MATCH_DTYPE", "float64")
HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, PKG)
from ganon_cli_v4 import GanonDetector
from flac_source import decode_flac_bytes

FS = 8000
DONORS = {"PATRICK-008_016_ae99.flac", "PATRICK-010_018_ae99.flac",
          "PATRICK-008_050_ae99.flac"}

_base = json.load(open(f"{PKG}/drone_8.2WAV.json"))
_base["stop_after_first_summary_json"] = False


def load(kind):
    out = []
    for fp in sorted(glob.glob(f"{HERE}/bursts/{kind}/*.flac")):
        sig, _ = decode_flac_bytes(open(fp, "rb").read(), target_fs=FS)
        out.append((os.path.basename(fp), sig))
    return out


def run(name, POS, NEG, tb, **over):
    c = dict(_base); c.update(over)
    cp = f"{HERE}/_cfg_ab_{name}.json"
    json.dump(c, open(cp, "w"))
    det = GanonDetector(config=f"{PKG}/ganon_config_8.2s.json", detection_config=cp,
                        template_bank=tb, module_root=PKG)

    def score(bursts, label):
        recs = []
        for bn, sig in bursts:
            with contextlib.redirect_stdout(io.StringIO()):
                res = det.detect(sig, FS, station="P", duration=len(sig) / FS)
            cands = res.get("candidates", [])
            recs.append({
                "burst": bn, "label": label, "fired": bool(cands),
                "n_cands": len(cands),
                "corr": max((float(k.correlation) for k in cands), default=0.0),
                "platforms": sorted({getattr(k, "platform", "?") for k in cands}),
                "max_nraw": max((int(getattr(k, "summary_raw_detection_count", 0) or 0)
                                 for k in cands), default=0),
                "prob_tp": next((float(k.prob_tp) for k in cands
                                 if k.prob_tp is not None), None),
                "fmin": min((float(k.min_freq) for k in cands), default=None) if cands else None,
                "fmax": max((float(k.max_freq) for k in cands), default=None) if cands else None,
            })
        return recs

    prec = score(POS, "pos"); nrec = score(NEG, "neg")
    drone = [r for r in prec if r["fired"] and any(p != "car" for p in r["platforms"])]
    drone_x = [r for r in drone if r["burst"] not in DONORS]
    n_x = len([r for r in prec if r["burst"] not in DONORS])
    fp = [r for r in nrec if r["fired"]]
    fp_car = [r for r in fp if r["platforms"] == ["car"]]
    print(f"{name:28} recall {len(drone):2}/70 ({100*len(drone)/70:3.0f}%)  "
          f"excl-donors {len(drone_x):2}/{n_x} ({100*len(drone_x)/max(1,n_x):3.0f}%)  "
          f"FP {len(fp):2}/70 ({100*len(fp)/70:3.0f}%, car-only {len(fp_car)})", flush=True)
    return {"name": name, "config": {k: c[k] for k in
            ("min_duration", "harmonic_requirement", "tp_model_threshold",
             "high_threshold")}, "bank": os.path.basename(tb),
            "pos": prec, "neg": nrec}


def main():
    POS, NEG = load("pos"), load("neg")
    print(f"loaded {len(POS)} pos / {len(NEG)} neg  (donors excluded from excl-donors col: {len(DONORS)})\n")
    out = []
    shaw = f"{PKG}/templates_drones_2temps.npz"
    out.append(run("baseline-shaw", POS, NEG, shaw))
    for nm in ("cluster8", "cluster10", "ridge8", "wide8"):
        out.append(run(f"dji-{nm}", POS, NEG, f"{PKG}/templates_drones_dji_{nm}.npz"))
    out.append(run("dji-combo", POS, NEG, f"{PKG}/templates_drones_dji.npz"))
    # nraw diagnostic: gate open (hreq=1) so the in-band count distribution is visible
    out.append(run("dji-combo-hreq1", POS, NEG, f"{PKG}/templates_drones_dji.npz",
                   harmonic_requirement=1))
    json.dump(out, open(f"{HERE}/_ab_results.json", "w"))
    print("\nwrote _ab_results.json")


if __name__ == "__main__":
    main()
