#!/usr/bin/env python3
"""Test whether relaxed gates recover the faint drone at 10 s chunks, and the FP
cost: run a DRONE window (17:15:30-17:17:00) and a BED window (17:08:00-17:09:30)
through a config with peak=0.1, min_duration=0.2, harmonic_requirement=3."""
import sys, os, json, subprocess, bisect, datetime as dt
import numpy as np
PKG = "/Users/josephwehlen/dev/drone-audio-sensor-pipeline/validator/ganon_v4_pkg"
DS = "/Users/josephwehlen/dev/drone-audio-sensor-pipeline/data/examples/june_17_drone_tests"
RAW = f"{DS}/_raw"; sys.path.insert(0, PKG); SR = 8000


def t_ms(h):
    H, M, S = map(int, h.split(":"))
    return dt.datetime(2026, 6, 17, H, M, S, tzinfo=dt.timezone.utc).timestamp() * 1000


def fo(tms):
    m = json.load(open(f"{RAW}/manifests/ARGOS-SHAW-SH096_17.json"))
    b = sorted(m["bursts"], key=lambda x: (x["captured_ms"], x["seq"]))
    cms = [x["captured_ms"] for x in b]; cum = [0]
    for x in b: cum.append(cum[-1] + x["samples"])
    i = bisect.bisect_right(cms, tms) - 1
    return cum[i] / SR + max(0.0, (tms - cms[i]) / 1000.0) if i >= 0 else 0.0


def win(a, b):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{fo(t_ms(a)):.3f}", "-t", f"{fo(t_ms(b))-fo(t_ms(a)):.3f}",
                          "-i", f"{RAW}/ARGOS-SHAW-SH096_17.flac", "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
                         capture_output=True).stdout
    return np.frombuffer(raw, np.int16)


def main():
    # 10 s chunk config
    base = json.load(open(f"{PKG}/ganon_config_8.2s.json"))
    base["template_chunking"]["chunk_duration_seconds"] = 10.0
    json.dump(base, open("/tmp/cfg10.json", "w"))
    # relaxed detection config
    det_cfg = json.load(open(f"{PKG}/cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json"))
    det_cfg["peak_threshold"] = 0.1; det_cfg["high_threshold"] = 0.1; det_cfg["low_threshold"] = 0.1
    det_cfg["min_duration"] = 0.2; det_cfg["harmonic_requirement"] = 3
    det_cfg["tp_model_stage1_threshold"] = 0.5; det_cfg["tp_model_stage2_threshold"] = 0.0
    json.dump(det_cfg, open("/tmp/recover.json", "w"))
    from ganon_cli_v4 import GanonDetector
    det = GanonDetector(config="/tmp/cfg10.json", detection_config="/tmp/recover.json",
                        template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)
    for label, a, b in [("DRONE 17:16", "17:15:30", "17:17:00"), ("BED 17:08", "17:08:00", "17:09:30")]:
        r = det.detect(win(a, b), SR)
        print(f"[{label}] fired={r['fired']} n_cand={r['n_candidates']} corr_max={r['correlation']:.4f}")
        for c in sorted(r.get("candidates") or [], key=lambda c: -c.correlation)[:5]:
            print(f"    corr={c.correlation:.3f} s1={c.prob_tp_stage1} s2={c.prob_tp_stage2} "
                  f"{c.min_freq:.0f}-{c.max_freq:.0f}Hz")


if __name__ == "__main__":
    main()
