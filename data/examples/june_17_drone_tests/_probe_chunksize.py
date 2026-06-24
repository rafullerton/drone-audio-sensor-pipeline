#!/usr/bin/env python3
"""Run the SH096 17:16 drone window through GANON at a given chunk size (arg) with
verbose + emit-despite-TP-threshold, and summarize: max correlation peak, max
detection DURATION (does a sustained track form?), harmonic matches, candidates."""
import sys, os, json, subprocess, bisect, io, re, datetime as dt
from contextlib import redirect_stdout, redirect_stderr
import numpy as np

os.environ["GANON_DETECTION_VERBOSE"] = "1"
REPO = "/Users/josephwehlen/dev/drone-audio-sensor-pipeline"
PKG = f"{REPO}/validator/ganon_v4_pkg"
DS = f"{REPO}/data/examples/june_17_drone_tests"
RAW = f"{DS}/_raw"
sys.path.insert(0, PKG)
SR = 8000
CHUNK_S = float(sys.argv[1])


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
    a, b = flac_off(t_ms("17:15:30")), flac_off(t_ms("17:17:00"))
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{b-a:.3f}",
                          "-i", f"{RAW}/ARGOS-SHAW-SH096_17.flac", "-f", "s16le",
                          "-ac", "1", "-ar", str(SR), "-"], capture_output=True).stdout
    pcm = np.frombuffer(raw, np.int16)
    base = json.load(open(f"{PKG}/ganon_config_8.2s.json"))
    base["template_chunking"]["chunk_duration_seconds"] = CHUNK_S
    cfg = f"/tmp/cfg_{CHUNK_S}.json"
    json.dump(base, open(cfg, "w"))
    from ganon_cli_v4 import GanonDetector
    det = GanonDetector(config=cfg, detection_config=f"{DS}/_lowthr.json",
                        template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)
    orig = det._args
    det._args = lambda od, *aa, **kk: (lambda ns: (setattr(ns, "emit_summary_json_despite_tp_threshold", True), ns)[1])(orig(od, *aa, **kk))
    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        r = det.detect(pcm, SR)
    out = buf.getvalue()
    durs = [float(x) for x in re.findall(r"duration=([0-9.]+)s", out)]
    peaks = [float(x) for x in re.findall(r"peak=([0-9.]+)", out)]
    harm = sum(int(x) for x in re.findall(r"matched detections in chunk: (\d+)", out))
    accepted = len(re.findall(r"REJECTED", out))
    print(f"chunk={CHUNK_S}s | max_corr={max(peaks or [0]):.4f} | max_detection_duration={max(durs or [0]):.2f}s "
          f"| n_peaks={len(peaks)} | harmonic_matches={harm} | n_cand={r['n_candidates']} | corr_final={r['correlation']:.4f}")


if __name__ == "__main__":
    main()
