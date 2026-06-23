#!/usr/bin/env python3
"""Probe an arbitrary SH096 hour-17 window through GANON (cascade 0.98 + a low-
threshold config to surface ANY correlation peak) and dump the extracted wav for
a spectrogram. Args: START_HMS END_HMS LABEL"""
import sys, os, json, subprocess, bisect, datetime as dt
import numpy as np

REPO = "/Users/josephwehlen/dev/drone-audio-sensor-pipeline"
PKG = f"{REPO}/validator/ganon_v4_pkg"
DS = f"{REPO}/data/examples/june_17_drone_tests"
RAW = f"{DS}/_raw"
sys.path.insert(0, PKG)
SR = 8000
A_HMS, B_HMS, LABEL = sys.argv[1], sys.argv[2], sys.argv[3]


def t_ms(hms):
    h, m, s = map(int, hms.split(":"))
    return dt.datetime(2026, 6, 17, h, m, s, tzinfo=dt.timezone.utc).timestamp() * 1000


def flac_off(target_ms):
    m = json.load(open(f"{RAW}/manifests/ARGOS-SHAW-SH096_17.json"))
    b = sorted(m["bursts"], key=lambda x: (x["captured_ms"], x["seq"]))
    cms = [x["captured_ms"] for x in b]
    cum = [0]
    for x in b:
        cum.append(cum[-1] + x["samples"])
    i = bisect.bisect_right(cms, target_ms) - 1
    return cum[i] / SR + max(0.0, (target_ms - cms[i]) / 1000.0) if i >= 0 else 0.0


def main():
    a, b = flac_off(t_ms(A_HMS)), flac_off(t_ms(B_HMS))
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{b-a:.3f}",
                          "-i", f"{RAW}/ARGOS-SHAW-SH096_17.flac", "-f", "s16le",
                          "-ac", "1", "-ar", str(SR), "-"], capture_output=True).stdout
    pcm = np.frombuffer(raw, np.int16)
    wavpath = f"/tmp/probe_{LABEL}.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{b-a:.3f}",
                    "-i", f"{RAW}/ARGOS-SHAW-SH096_17.flac", "-ac", "1", "-ar", str(SR), wavpath])
    rms = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2))) if pcm.size else 0
    print(f"[{LABEL}] {A_HMS}-{B_HMS}Z flac_off={a:.0f}-{b:.0f}s n={pcm.size} rms={rms:.0f} wav={wavpath}")
    from ganon_cli_v4 import GanonDetector
    for det_cfg, tag in [(f"{PKG}/cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json", "cascade0.98"),
                         (f"{DS}/_lowthr.json", "lowthr0.05")]:
        det = GanonDetector(config=f"{PKG}/ganon_config_8.2s.json", detection_config=det_cfg,
                            template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)
        r = det.detect(pcm, SR)
        print(f"  [{tag}] fired={r['fired']} n_cand={r['n_candidates']} corr_max={r['correlation']:.4f}")
        for c in sorted(r.get("candidates") or [], key=lambda c: -c.correlation)[:6]:
            print(f"      off={c.start_seconds:.0f}s corr={c.correlation:.4f} s1={c.prob_tp_stage1} s2={c.prob_tp_stage2}")


if __name__ == "__main__":
    main()
