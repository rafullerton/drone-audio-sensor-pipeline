#!/usr/bin/env python3
"""Round 2: time-invariant DJI templates + open-gate diagnostic.

Round-1 texture crops scored 0% recall INCLUDING donor self-match: min_duration
0.45 measures the CORRELATION-region bbox, and texture NCC decorrelates within a
few columns (wobble breaks time-translation invariance) -> ~0.1 s spikes. Shaw
templates only work because a flat ridge slides along time losslessly.

New candidates (all time-invariant along the template width):
  combbar8 / combbar10 — time-averaged column profile of the round-1 cluster
      crop (76 rows, 700-1004 Hz) tiled to 0.4 s: real DJI harmonic-stack
      spacing, zero time structure.
  combbar-pair bank    — shaw 2 + both comb bars.
  thickflat60/100      — synthetic flat bars 60/100 Hz thick x 0.4 s
      (template_bank.make_flat_template): pure wobble-tolerant ridge catcher.

Runs each at prod knobs, plus hreq sensitivity (4, 6) for the best shape, plus
an open-gate diagnostic on combbar-pair (min_duration 0.05, hreq 1, TP gate off)
recording nraw/corr/platform per burst -> the data for the hreq + car answers.
Appends everything to _ab_results.json (round2 key).
"""
import os, sys, json, glob, io, contextlib
import numpy as np

os.environ.setdefault("GANON_MATCH_DTYPE", "float64")
HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, PKG)
from ganon_cli_v4 import GanonDetector, compute_spectrogram, apply_whitening_with_valid_mask
from template_bank import normalize_template, make_flat_template
from template_bank_io import load_template_bank, save_template_bank
from flac_source import decode_flac_bytes

FS = 8000
W_COLS = 16                       # 0.4 s at dt=0.025
DONORS = {"PATRICK-008_016_ae99.flac", "PATRICK-010_018_ae99.flac",
          "PATRICK-008_050_ae99.flac"}
_base = json.load(open(f"{PKG}/drone_8.2WAV.json"))
_base["stop_after_first_summary_json"] = False


def whitened(path):
    sig, _ = decode_flac_bytes(open(path, "rb").read(), target_fs=FS)
    freqs, times, raw_db, _ = compute_spectrogram(sig, FS, 1, 0.25, 90.0)
    return freqs, apply_whitening_with_valid_mask(
        raw_db, np.ones(raw_db.shape[1], dtype=bool), vertical=True, horizontal=True)


def comb_bar(donor, h_rows=76, w_cols=W_COLS, f_lo=700.0, f_hi=1600.0, top_k=6):
    freqs, disp = whitened(os.path.join(HERE, donor))
    rows = np.where((freqs >= f_lo) & (freqs <= f_hi))[0]
    best = (-1e9, None)
    for r0 in range(rows[0], rows[-1] - h_rows, 2):
        med = np.median(disp[r0:r0 + h_rows, :], axis=1)
        score = float(np.sort(med)[::-1][:top_k].mean())
        if score > best[0]:
            best = (score, r0)
    r0 = best[1]
    profile = np.median(disp[r0:r0 + h_rows, :], axis=1)   # sustained column profile
    patch = np.tile(profile[:, None], (1, w_cols))
    return normalize_template(patch), freqs[r0], freqs[r0 + h_rows]


def build_banks():
    shaw = load_template_bank(f"{PKG}/templates_drones_2temps.npz")
    cb8, f0a, f1a = comb_bar("bursts/pos/PATRICK-008_016_ae99.flac")
    cb10, f0b, f1b = comb_bar("bursts/pos/PATRICK-010_018_ae99.flac")
    print(f"combbar8  {cb8.shape} ({f0a:.0f}-{f1a:.0f} Hz)   combbar10 {cb10.shape} ({f0b:.0f}-{f1b:.0f} Hz)")
    banks = {}
    for nm, t in (("combbar8", cb8), ("combbar10", cb10)):
        b = dict(shaw); b[f"dji_{nm}"] = t
        p = f"{PKG}/templates_drones_dji_{nm}.npz"; save_template_bank(p, b); banks[nm] = p
    b = dict(shaw); b["dji_combbar8"] = cb8; b["dji_combbar10"] = cb10
    p = f"{PKG}/templates_drones_dji.npz"; save_template_bank(p, b); banks["combbar-pair"] = p
    for th_hz in (60, 100):
        t = make_flat_template(height=2 * (th_hz // 4) + 9, width=W_COLS,
                               thickness=max(1, th_hz // 4))
        b = dict(shaw); b[f"dji_thickflat{th_hz}"] = t
        p = f"{PKG}/templates_drones_dji_thickflat{th_hz}.npz"
        save_template_bank(p, b); banks[f"thickflat{th_hz}"] = p
    return banks


def run(name, POS, NEG, tb, **over):
    c = dict(_base); c.update(over)
    cp = f"{HERE}/_cfg_r2_{name}.json"; json.dump(c, open(cp, "w"))
    det = GanonDetector(config=f"{PKG}/ganon_config_8.2s.json", detection_config=cp,
                        template_bank=tb, module_root=PKG)

    def score(bursts, label):
        recs = []
        for bn, sig in bursts:
            with contextlib.redirect_stdout(io.StringIO()):
                res = det.detect(sig, FS, station="P", duration=len(sig) / FS)
            cands = res.get("candidates", [])
            recs.append({"burst": bn, "label": label, "fired": bool(cands),
                         "corr": max((float(k.correlation) for k in cands), default=0.0),
                         "platforms": sorted({getattr(k, "platform", "?") for k in cands}),
                         "max_nraw": max((int(getattr(k, "summary_raw_detection_count", 0) or 0)
                                          for k in cands), default=0),
                         "prob_tp": next((float(k.prob_tp) for k in cands
                                          if k.prob_tp is not None), None),
                         "span_s": max((float(k.end_seconds - k.start_seconds) for k in cands),
                                       default=0.0),
                         "fmin": min((float(k.min_freq) for k in cands), default=0.0),
                         "fmax": max((float(k.max_freq) for k in cands), default=0.0)})
        return recs

    prec, nrec = score(POS, "pos"), score(NEG, "neg")
    drone = [r for r in prec if r["fired"] and any(p != "car" for p in r["platforms"])]
    drone_x = [r for r in drone if r["burst"] not in DONORS]
    fp = [r for r in nrec if r["fired"]]
    fpc = [r for r in fp if r["platforms"] == ["car"]]
    print(f"{name:30} recall {len(drone):2}/70 ({100*len(drone)/70:3.0f}%)  "
          f"excl-donors {len(drone_x):2}/67 ({100*len(drone_x)/67:3.0f}%)  "
          f"FP {len(fp):2}/70 ({100*len(fp)/70:3.0f}%, car-only {len(fpc)})", flush=True)
    return {"name": name, "bank": os.path.basename(tb),
            "config": {k: c.get(k) for k in ("min_duration", "harmonic_requirement",
                                             "tp_model_threshold", "tp_model_bundle_path")},
            "pos": prec, "neg": nrec}


def load(kind):
    out = []
    for fp in sorted(glob.glob(f"{HERE}/bursts/{kind}/*.flac")):
        sig, _ = decode_flac_bytes(open(fp, "rb").read(), target_fs=FS)
        out.append((os.path.basename(fp), sig))
    return out


def main():
    banks = build_banks()
    POS, NEG = load("pos"), load("neg")
    out = []
    for nm in ("combbar8", "combbar10", "combbar-pair", "thickflat60", "thickflat100"):
        out.append(run(f"{nm}-prod", POS, NEG, banks[nm]))
    out.append(run("combbar-pair-hreq6", POS, NEG, banks["combbar-pair"], harmonic_requirement=6))
    out.append(run("combbar-pair-hreq4", POS, NEG, banks["combbar-pair"], harmonic_requirement=4))
    out.append(run("DIAG-open-gate", POS, NEG, banks["combbar-pair"],
                   min_duration=0.05, harmonic_requirement=1, tp_model_bundle_path=""))
    prev = json.load(open(f"{HERE}/_ab_results.json"))
    json.dump({"round1": prev, "round2": out}, open(f"{HERE}/_ab_results.json", "w"))
    print("\nappended round2 to _ab_results.json")


if __name__ == "__main__":
    main()
