#!/usr/bin/env python3
"""Run GANON on the SH096 17:16 drone window with emit-despite-TP-threshold ON
(inject the flag into the warm detector's args) + GANON_DETECTION_VERBOSE=1, so
candidates that correlate but fail the TP gate are KEPT and their signal info
(correlation, freqs, features) is emitted instead of silently dropped."""
import sys, os, json, subprocess, bisect, glob, datetime as dt
import numpy as np

os.environ["GANON_DETECTION_VERBOSE"] = "1"
REPO = "/Users/josephwehlen/dev/drone-audio-sensor-pipeline"
PKG = f"{REPO}/validator/ganon_v4_pkg"
DS = f"{REPO}/data/examples/june_17_drone_tests"
RAW = f"{DS}/_raw"
sys.path.insert(0, PKG)
SR = 8000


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
    from ganon_cli_v4 import GanonDetector
    det = GanonDetector(config=f"{PKG}/ganon_config_8.2s.json",
        detection_config=f"{DS}/_lowthr.json",          # peak/high/low = 0.001
        template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)
    # inject emit-despite-TP-threshold into the warm detector's arg namespace
    orig = det._args
    def newargs(od, *aa, **kk):
        ns = orig(od, *aa, **kk)
        ns.emit_summary_json_despite_tp_threshold = True
        return ns
    det._args = newargs
    outdir = "/tmp/ganon_emit"
    os.makedirs(outdir, exist_ok=True)
    for f in glob.glob(f"{outdir}/*"):
        os.remove(f)
    r = det.detect(pcm, SR, output_dir=outdir, verbose=True)
    print(f"\n=== RESULT n_cand={r['n_candidates']} corr_max={r['correlation']:.4f} ===")
    for c in sorted(r.get("candidates") or [], key=lambda c: -c.correlation)[:10]:
        print(f"  cand corr={c.correlation:.4f} s1={c.prob_tp_stage1} s2={c.prob_tp_stage2} "
              f"maxF={c.max_freq:.0f} minF={c.min_freq:.0f} rawdet={c.summary_raw_detection_count}")
    js = sorted(glob.glob(f"{outdir}/*.json"))
    print(f"=== emitted JSON files: {len(js)} ===")
    if js:
        print(json.dumps(json.load(open(js[0])), indent=2)[:1800])


if __name__ == "__main__":
    main()
