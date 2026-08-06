#!/usr/bin/env python3
"""Characterize the DJI signature in GANON's whitened-spectrogram space.

For top-AE pos bursts and a few hard negs: compute the exact production
spectrogram (8 kHz, 0.25 s hann, 90 % overlap, V+H median whitening), then per
burst report the most SUSTAINED ridges (rows ranked by median whitened dB over
time), their persistence (fraction of columns above half the row peak), and the
band-integrated profile — the facts needed to place/size a template crop.
"""
import os, sys, glob
import numpy as np

os.environ.setdefault("GANON_MATCH_DTYPE", "float64")
HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, PKG)
from ganon_cli_v4 import compute_spectrogram, apply_whitening_with_valid_mask
from flac_source import decode_flac_bytes

FS = 8000


def whitened(sig):
    freqs, times, raw_db, _ = compute_spectrogram(sig, FS, 1, 0.25, 90.0)
    valid = np.ones(len(times), dtype=bool)
    disp = apply_whitening_with_valid_mask(raw_db, valid, vertical=True, horizontal=True)
    return freqs, times, disp


def ridge_report(name, sig, nfmax=3000.0, top=6):
    freqs, times, disp = whitened(sig)
    fmask = (freqs >= 80) & (freqs <= nfmax)
    rows = np.where(fmask)[0]
    med = np.median(disp[rows, :], axis=1)          # sustained level per row
    order = rows[np.argsort(med)[::-1][:top]]
    print(f"\n{name}  ({len(times)} cols x {len(freqs)} rows, dt={times[1]-times[0]:.3f}s)")
    for r in sorted(order, key=lambda r: freqs[r]):
        row = disp[r, :]
        peak = row.max()
        persist = float(np.mean(row > 0.5 * peak)) if peak > 0 else 0.0
        print(f"  ridge {freqs[r]:7.1f} Hz  med={np.median(row):6.2f} dB  "
              f"peak={peak:6.2f}  persist>{0.5:.1f}peak: {persist:4.0%}")
    prof = np.median(disp, axis=1)
    for lo, hi in ((80, 300), (300, 600), (600, 1200), (1200, 2250), (2250, 3500)):
        m = (freqs >= lo) & (freqs < hi)
        print(f"  band {lo:4}-{hi:<4} median-whitened {np.median(prof[m]):6.2f} dB  "
              f"max-row {prof[m].max():6.2f}")


def main():
    pos = sorted(glob.glob(f"{HERE}/bursts/pos/*.flac"))
    neg = sorted(glob.glob(f"{HERE}/bursts/neg/*.flac"))
    pos.sort(key=lambda p: -int(p.rsplit("_ae", 1)[1][:2]))
    print("=== TOP-AE POSITIVES ===")
    for fp in pos[:6]:
        sig, _ = decode_flac_bytes(open(fp, "rb").read(), target_fs=FS)
        ridge_report(os.path.basename(fp), sig)
    print("\n=== HARD NEGATIVES (road noise) ===")
    for fp in neg[:3]:
        sig, _ = decode_flac_bytes(open(fp, "rb").read(), target_fs=FS)
        ridge_report(os.path.basename(fp), sig)


if __name__ == "__main__":
    main()
