#!/usr/bin/env python3
"""Cut DJI template candidates from whitened spectrograms of donor pos bursts.

For each donor: exact production spectrogram (8 kHz, 0.25 s, 90 %, V+H median
whitening), then pick the (band x window) crop that maximizes summed sustained
ridge energy (mean of top-K row medians inside the crop) — i.e. the densest
harmonic-cluster texture, wobble included. Normalized zero-mean/unit-L2 like
template_bank.normalize_template. Writes one bank per candidate:
  templates_drones_dji_<name>.npz = shaw 2 temps + the DJI cut
plus templates_drones_dji.npz (best pair: cluster cuts from two devices).
"""
import os, sys
import numpy as np

os.environ.setdefault("GANON_MATCH_DTYPE", "float64")
HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, PKG)
from ganon_cli_v4 import compute_spectrogram, apply_whitening_with_valid_mask
from template_bank import normalize_template
from template_bank_io import load_template_bank, save_template_bank
from flac_source import decode_flac_bytes

FS = 8000
DF, DT = 4.0, 0.025


def whitened(path):
    sig, _ = decode_flac_bytes(open(path, "rb").read(), target_fs=FS)
    freqs, times, raw_db, _ = compute_spectrogram(sig, FS, 1, 0.25, 90.0)
    disp = apply_whitening_with_valid_mask(
        raw_db, np.ones(len(times), dtype=bool), vertical=True, horizontal=True)
    return freqs, times, disp


def best_crop(disp, freqs, h_rows, w_cols, f_lo, f_hi, top_k):
    """Slide (h_rows x w_cols) over [f_lo,f_hi]; score = mean of top_k row medians."""
    rows = np.where((freqs >= f_lo) & (freqs <= f_hi))[0]
    best = (-1e9, None)
    for r0 in range(rows[0], rows[-1] - h_rows, 2):
        for c0 in range(0, disp.shape[1] - w_cols, 4):
            patch = disp[r0:r0 + h_rows, c0:c0 + w_cols]
            med = np.median(patch, axis=1)
            score = float(np.sort(med)[::-1][:top_k].mean())
            if score > best[0]:
                best = (score, (r0, c0))
    (r0, c0) = best[1]
    return disp[r0:r0 + h_rows, c0:c0 + w_cols].copy(), best[0], freqs[r0], freqs[r0 + h_rows]


CANDIDATES = [
    # name, donor, height_rows, width_cols, search band, top_k ridge rows
    ("cluster8",  "bursts/pos/PATRICK-008_016_ae99.flac", 76, 32, 700.0, 1600.0, 6),  # 304 Hz x 0.8 s
    ("cluster10", "bursts/pos/PATRICK-010_018_ae99.flac", 76, 32, 700.0, 1600.0, 6),
    ("ridge8",    "bursts/pos/PATRICK-008_016_ae99.flac", 38, 23, 400.0, 1600.0, 2),  # shaw-shaped
    ("wide8",     "bursts/pos/PATRICK-008_050_ae99.flac", 120, 24, 300.0, 2250.0, 8), # 480 Hz x 0.6 s
]


def main():
    shaw = load_template_bank(f"{PKG}/templates_drones_2temps.npz")
    cuts = {}
    for name, donor, h, w, flo, fhi, k in CANDIDATES:
        freqs, _, disp = whitened(os.path.join(HERE, donor))
        patch, score, f0, f1 = best_crop(disp, freqs, h, w, flo, fhi, k)
        cuts[name] = normalize_template(patch)
        print(f"{name:10} donor={os.path.basename(donor)}  crop {patch.shape[0]}x{patch.shape[1]} "
              f"({f0:.0f}-{f1:.0f} Hz x {patch.shape[1]*DT:.2f} s)  ridge-score={score:.2f} dB")
        bank = dict(shaw)
        bank[f"dji_{name}"] = cuts[name]
        save_template_bank(f"{PKG}/templates_drones_dji_{name}.npz", bank)
    combo = dict(shaw)
    combo["dji_cluster8"] = cuts["cluster8"]
    combo["dji_cluster10"] = cuts["cluster10"]
    save_template_bank(f"{PKG}/templates_drones_dji.npz", combo)
    print("banks written to", PKG)


if __name__ == "__main__":
    main()
