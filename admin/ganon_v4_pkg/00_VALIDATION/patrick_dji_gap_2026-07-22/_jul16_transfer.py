#!/usr/bin/env python3
"""Do the jul_16 Patrick DJI flybys help the jul_22 gap? Transfer experiment.

1) Find the strongest 10 s moments inside PATRICK-007's ground-truth flyby
   windows (16 kHz clip -> 8 kHz), report ridge persistence vs the jul_22
   numbers (10-27 %).
2) Cut texture + comb-bar templates from the best moments, write banks
   (shaw 2 + cut).
3) A/B those banks on the jul_22 70/70 per-burst set (same methodology).
"""
import os, sys, json, glob, io, contextlib, subprocess
import numpy as np

os.environ.setdefault("GANON_MATCH_DTYPE", "float64")
HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, PKG)
from ganon_cli_v4 import GanonDetector, compute_spectrogram, apply_whitening_with_valid_mask
from template_bank import normalize_template
from template_bank_io import load_template_bank, save_template_bank
from flac_source import decode_flac_bytes

FS = 8000
REPO = os.path.abspath(os.path.join(PKG, "..", ".."))
J16 = os.path.join(REPO, "data", "examples", "jul_16_patrick_flybys")
CLIP = os.path.join(J16, "patrick-007.flac")


def seg8k(off, dur=10.0):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0,off):.2f}", "-t", f"{dur:.2f}",
                          "-i", CLIP, "-f", "s16le", "-ac", "1", "-ar", str(FS), "-"],
                         capture_output=True).stdout
    x = np.frombuffer(raw, np.int16).astype(np.float64)
    p = np.max(np.abs(x)) or 1.0
    return x / p


def whitened(sig):
    freqs, times, raw_db, _ = compute_spectrogram(sig, FS, 1, 0.25, 90.0)
    return freqs, apply_whitening_with_valid_mask(
        raw_db, np.ones(raw_db.shape[1], dtype=bool), vertical=True, horizontal=True)


def band_score(disp, freqs, f_lo=700, f_hi=1600, top_k=6):
    rows = np.where((freqs >= f_lo) & (freqs <= f_hi))[0]
    med = np.median(disp[rows, :], axis=1)
    return float(np.sort(med)[::-1][:top_k].mean())


def main():
    gt = json.load(open(os.path.join(J16, "ground_truth.json")))
    fb = gt["devices"]["PATRICK-007"]["flybys"]
    # 1) scan flyby windows in 10 s steps for the strongest DJI moments
    cands = []
    for f in fb:
        o = f["off_start_s"]
        while o + 10.0 <= f["off_end_s"]:
            sig = seg8k(o)
            freqs, disp = whitened(sig)
            cands.append((band_score(disp, freqs), o, f["start"], f["max_alt_ft"]))
            o += 10.0
    cands.sort(reverse=True)
    print("top jul_16 P7 moments (band-score = mean top-6 row medians, 700-1600 Hz):")
    for s, o, st, alt in cands[:6]:
        print(f"  off={o:7.1f}s  flyby {st} alt {alt}ft  score={s:5.2f} dB")

    # persistence stats for the best moment vs jul_22 (10-27 %)
    best_off = cands[0][1]
    sig = seg8k(best_off)
    freqs, disp = whitened(sig)
    rows = np.where((freqs >= 700) & (freqs <= 1600))[0]
    med = np.median(disp[rows, :], axis=1)
    top_rows = rows[np.argsort(med)[::-1][:6]]
    print(f"\nbest moment off={best_off:.1f}s ridge persistence (>0.5*peak):")
    for r in sorted(top_rows, key=lambda r: freqs[r]):
        row = disp[r, :]
        print(f"  {freqs[r]:7.1f} Hz  med={np.median(row):5.2f} dB  persist={np.mean(row > 0.5*row.max()):4.0%}")

    # 2) cut texture + comb from the best two distinct moments
    shaw = load_template_bank(f"{PKG}/templates_drones_2temps.npz")
    banks = {}
    for i, (s, o, _, _) in enumerate(cands[:2]):
        sig = seg8k(o)
        freqs, disp = whitened(sig)
        rows = np.where((freqs >= 600) & (freqs <= 1800))[0]
        best = (-1e9, None)
        H, W = 76, 24
        for r0 in range(rows[0], rows[-1] - H, 2):
            for c0 in range(0, disp.shape[1] - W, 4):
                patch = disp[r0:r0 + H, c0:c0 + W]
                sc = float(np.sort(np.median(patch, axis=1))[::-1][:6].mean())
                if sc > best[0]:
                    best = (sc, (r0, c0))
        r0, c0 = best[1]
        tex = normalize_template(disp[r0:r0 + H, c0:c0 + W].copy())
        prof = np.median(disp[r0:r0 + H, :], axis=1)
        comb = normalize_template(np.tile(prof[:, None], (1, 16)))
        print(f"cut j16m{i}: {freqs[r0]:.0f}-{freqs[r0+H]:.0f} Hz  score={best[0]:.2f}")
        for kind, t in (("tex", tex), ("comb", comb)):
            b = dict(shaw); b[f"dji_j16m{i}_{kind}"] = t
            p = f"{PKG}/templates_drones_dji_j16m{i}{kind}.npz"
            save_template_bank(p, b); banks[f"j16m{i}-{kind}"] = p

    # 3) A/B on the jul_22 held-out set
    _base = json.load(open(f"{PKG}/drone_8.2WAV.json"))
    _base["stop_after_first_summary_json"] = False

    def load_bursts(kind):
        out = []
        for fp in sorted(glob.glob(f"{HERE}/bursts/{kind}/*.flac")):
            s, _ = decode_flac_bytes(open(fp, "rb").read(), target_fs=FS)
            out.append((os.path.basename(fp), s))
        return out

    POS, NEG = load_bursts("pos"), load_bursts("neg")
    print(f"\nA/B on jul_22 set ({len(POS)}/{len(NEG)}):")
    for name, tb in banks.items():
        cp = f"{HERE}/_cfg_j16_{name}.json"
        json.dump(dict(_base), open(cp, "w"))
        det = GanonDetector(config=f"{PKG}/ganon_config_8.2s.json", detection_config=cp,
                            template_bank=tb, module_root=PKG)
        def score(bursts):
            fired = drone = 0
            for _, s in bursts:
                with contextlib.redirect_stdout(io.StringIO()):
                    res = det.detect(s, FS, station="P", duration=len(s) / FS)
                cands_ = res.get("candidates", [])
                if cands_:
                    fired += 1
                    if any(getattr(k, "platform", "?") != "car" for k in cands_):
                        drone += 1
            return fired, drone
        pf, pd = score(POS); nf, _ = score(NEG)
        print(f"  {name:12} recall {pd:2}/70 ({100*pd/70:3.0f}%)  pos-fired {pf:2}  FP {nf:2}/70 ({100*nf/70:3.0f}%)",
              flush=True)


if __name__ == "__main__":
    main()
