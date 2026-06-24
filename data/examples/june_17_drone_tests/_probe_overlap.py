#!/usr/bin/env python3
"""Sliding overlapping 10 s windows (5 s hop) with the STOCK cascade (0.98) over a
DRONE region and a BED region — does overlap recover detections aligned chunking
misses, and at what FP cost?"""
import sys, os, json, subprocess, bisect, datetime as dt
import numpy as np
PKG = "/Users/josephwehlen/dev/drone-audio-sensor-pipeline/validator/ganon_v4_pkg"
DS = "/Users/josephwehlen/dev/drone-audio-sensor-pipeline/data/examples/june_17_drone_tests"
RAW = f"{DS}/_raw"; sys.path.insert(0, PKG); SR = 8000


def t_ms(h):
    H, M, S = map(int, h.split(":")); return dt.datetime(2026, 6, 17, H, M, S, tzinfo=dt.timezone.utc).timestamp() * 1000


def fo(tms):
    m = json.load(open(f"{RAW}/manifests/ARGOS-SHAW-SH096_17.json"))
    b = sorted(m["bursts"], key=lambda x: (x["captured_ms"], x["seq"])); cms = [x["captured_ms"] for x in b]; cum = [0]
    for x in b: cum.append(cum[-1] + x["samples"])
    i = bisect.bisect_right(cms, tms) - 1
    return cum[i] / SR + max(0.0, (tms - cms[i]) / 1000.0) if i >= 0 else 0.0


def grab(a_s, dur):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{a_s:.3f}", "-t", f"{dur:.3f}",
                          "-i", f"{RAW}/ARGOS-SHAW-SH096_17.flac", "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
                         capture_output=True).stdout
    return np.frombuffer(raw, np.int16)


def main():
    base = json.load(open(f"{PKG}/ganon_config_8.2s.json")); base["template_chunking"]["chunk_duration_seconds"] = 10.0
    json.dump(base, open("/tmp/cfg10o.json", "w"))
    from ganon_cli_v4 import GanonDetector
    det = GanonDetector(config="/tmp/cfg10o.json",
                        detection_config=f"{PKG}/cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json",
                        template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)
    for label, start in [("DRONE", "17:15:00"), ("BED", "17:07:00")]:
        s0 = fo(t_ms(start)); fired = 0; n = 0
        for off in range(0, 170, 5):  # 0-10,5-15,...,165-175 (50% overlap)
            n += 1
            r = det.detect(grab(s0 + off, 10), SR)
            if r["fired"]:
                fired += 1
                print(f"  [{label}] window {off}-{off+10}s FIRED corr={r['correlation']:.3f}")
        print(f"[{label}] {fired}/{n} overlapping windows fired")


if __name__ == "__main__":
    main()
