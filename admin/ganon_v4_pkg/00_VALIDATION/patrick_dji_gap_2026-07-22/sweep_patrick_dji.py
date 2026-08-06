#!/usr/bin/env python3
"""Per-burst GANON recall/FP sweep for the Patrick DJI-flyby gap (2026-07-22).

Runs each AE-labeled 5s burst directly through the warm GanonDetector (exact
alignment, no FLAC/wall-clock mapping). recall = AE-drone bursts that fire with a
non-car classification; FP = AE-quiet hard-negative bursts that fire.

    <ganon venv>/bin/python sweep_patrick_dji.py

Ground truth: bursts/pos = 70 bursts AE_drone_score>=0.85 (DJI flybys), bursts/neg =
70 bursts AE_drone_score<=0.05 (quiet / hard negatives), pulled from the live
detection_candidates audio field. labels.json lists (label, device, ae_score).
"""
import os, sys, json, glob, io, contextlib
os.environ.setdefault("GANON_MATCH_DTYPE", "float64")   # reproduce prod numerics
HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(os.path.dirname(HERE))             # .../ganon_v4_pkg
sys.path.insert(0, PKG)
from ganon_cli_v4 import GanonDetector
from flac_source import decode_flac_bytes
TARGET_FS = 8000

def load(kind):
    out = []
    for fp in sorted(glob.glob(f"{HERE}/bursts/{kind}/*.flac")):
        sig, _ = decode_flac_bytes(open(fp, "rb").read(), target_fs=TARGET_FS)
        out.append((os.path.basename(fp), sig))
    return out

_base = json.load(open(f"{PKG}/drone_8.2WAV.json")); _base["stop_after_first_summary_json"] = False

def run(name, POS, NEG, tb=f"{PKG}/templates_drones_2temps.npz", **over):
    c = dict(_base); c.update(over)
    cp = f"{HERE}/_cfg_{name}.json"; json.dump(c, open(cp, "w"))
    det = GanonDetector(config=f"{PKG}/ganon_config_8.2s.json", detection_config=cp,
                        template_bank=tb, module_root=PKG)
    def score(bursts):
        fired = drone = car = 0
        for _, sig in bursts:
            with contextlib.redirect_stdout(io.StringIO()):
                res = det.detect(sig, TARGET_FS, station="P", network="", start_time=None,
                                 duration=len(sig) / TARGET_FS, verbose=False)
            cands = res.get("candidates", [])
            if cands:
                fired += 1
                plats = [getattr(x, "platform", "?") for x in cands]
                if any(p != "car" for p in plats): drone += 1
                if all(p == "car" for p in plats): car += 1
        return fired, drone, car
    pf, pd, pc = score(POS); nf, nd, nc = score(NEG)
    print(f"{name:34}  recall(drone) {pd:2}/{len(POS)} ({100*pd/len(POS):4.0f}%)  "
          f"pos-fired {pf:2} (car {pc:2})   FP {nf:2}/{len(NEG)} ({100*nf/len(NEG):4.0f}%, car {nc})", flush=True)

def main():
    POS, NEG = load("pos"), load("neg")
    print(f"loaded {len(POS)} pos + {len(NEG)} neg bursts\n")
    print(f"{'config':34}  recall (drone-classified)          false-positive")
    run("baseline dur.45 hreq10 thr.3 tp.6", POS, NEG)
    run("dur.2+hreq4+tp.3 (best knobs)", POS, NEG, min_duration=0.2, harmonic_requirement=4, tp_model_threshold=0.3)
    # >>> GANON chat: drop a DJI template into the bank and re-run to compare <<<
    # run("dji-template", POS, NEG, tb=f"{PKG}/templates_drones_dji.npz")

if __name__ == "__main__":
    main()
