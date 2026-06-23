#!/usr/bin/env python3
"""Probe SH096 @ 17:16Z (a drone clearly visible in the QST spectrogram) through
the GANON cascade with whatever ganon_cli_v4.py is staged. Extracts the window
from the raw hour-17 FLAC via the manifest (exact FLAC offset), runs detect at
8.2 s and 5 s, prints correlation/candidates. Arg: a label (e.g. v6p / baseline)."""
import sys, os, json, subprocess, bisect, datetime as dt
import numpy as np

REPO = "/Users/josephwehlen/dev/drone-audio-sensor-pipeline"
PKG = f"{REPO}/validator/ganon_v4_pkg"
DS = f"{REPO}/data/examples/june_17_drone_tests"
RAW = f"{DS}/_raw"
sys.path.insert(0, PKG)
SR = 8000
LABEL = sys.argv[1] if len(sys.argv) > 1 else "?"
WIN = ("17:14:30", "17:17:30")  # generous window around 17:16Z


def t_ms(hms):
    h, m, s = map(int, hms.split(":"))
    return dt.datetime(2026, 6, 17, h, m, s, tzinfo=dt.timezone.utc).timestamp() * 1000


def flac_offset_s(manifest_path, target_ms):
    m = json.load(open(manifest_path))
    b = sorted(m["bursts"], key=lambda x: (x["captured_ms"], x["seq"]))
    cms = [x["captured_ms"] for x in b]
    cum = [0]
    for x in b:
        cum.append(cum[-1] + x["samples"])
    i = bisect.bisect_right(cms, target_ms) - 1
    if i < 0:
        return 0.0
    return cum[i] / SR + max(0.0, (target_ms - cms[i]) / 1000.0)


def main():
    man = f"{RAW}/manifests/ARGOS-SHAW-SH096_17.json"
    flac = f"{RAW}/ARGOS-SHAW-SH096_17.flac"
    a = flac_offset_s(man, t_ms(WIN[0]))
    b = flac_offset_s(man, t_ms(WIN[1]))
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{b-a:.3f}",
                          "-i", flac, "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
                         capture_output=True).stdout
    pcm = np.frombuffer(raw, np.int16)
    rms = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2))) if pcm.size else 0
    print(f"[{LABEL}] window {WIN[0]}-{WIN[1]}Z  flac_off={a:.0f}-{b:.0f}s  n={pcm.size} rms={rms:.0f}")
    from ganon_cli_v4 import GanonDetector
    for cfg, tag in [(f"{PKG}/ganon_config_8.2s.json", "8.2s"), (f"{DS}/ganon_config_5s.json", "5s")]:
        det = GanonDetector(config=cfg,
            detection_config=f"{PKG}/cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json",
            template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)
        r = det.detect(pcm, SR)
        print(f"  [{LABEL}/{tag}] fired={r['fired']} n_cand={r['n_candidates']} corr_max={r['correlation']:.4f}")
        for c in (r.get("candidates") or [])[:6]:
            print(f"      off={c.start_seconds:.0f}s corr={c.correlation:.4f} "
                  f"s1={c.prob_tp_stage1} s2={c.prob_tp_stage2}")


if __name__ == "__main__":
    main()
