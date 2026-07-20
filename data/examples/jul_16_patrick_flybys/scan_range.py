#!/usr/bin/env python3
"""Scan PATRICK-007, 2026-07-16 17:00-20:17Z, for EVERY GANON hit (suppression
ignored), across AE in {off, 0.5, 0.1} x GANON stage1 in {0.1, 0.0}.

GANON is run with the stage1=0.0 config (every candidate surfaces) over the hour
FLACs in chunks; each candidate is mapped back to its exact 5 s burst via the
manifest (captured_ms + cumulative samples), so timestamps are exact. AE (Angels
Envy) is scored per candidate-bearing burst for the gate. A "GANON hit" at
stage1=X means the burst has a template candidate with prob_tp_stage1 >= X (corr
>= 0.3 already applied by GANON, stage2 threshold 0.0 passes all).

Two-venv split (TF for AE, sklearn-1.8 for GANON), so this runs in two passes and
writes an intermediate _scan_raw.json. Pass selected by argv:
  scan_range.py ganon   # (dataset .venv) GANON candidates per burst -> _scan_raw.json
  scan_range.py ae       # (yamnet .venv) add AE scores to hit bursts
  scan_range.py csv      # emit _p7_scan.csv from _scan_raw.json (all 6 variations)
"""
import bisect, csv, json, os, subprocess, sys
import datetime as dt
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(HERE, "_raw")
MANI = os.path.join(RAW, "manifests")
PKG = os.path.abspath(os.path.join(HERE, "..", "..", "..", "validator", "ganon_v4_pkg"))
DEV = "PATRICK-007"
HOURS = [17, 18, 19, 20]
SR16 = 16000
SR8 = 8000
CHUNK_S = 120.0
RAWJSON = os.path.join(HERE, "_scan_raw.json")
FLYBYS = [("18:25:18", "18:29:42"), ("18:29:46", "18:32:10"), ("19:00:46", "19:15:49"),
          ("19:47:15", "19:54:52"), ("19:54:53", "19:56:22"), ("19:57:01", "19:58:06")]


def hms(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%H:%M:%S")


def in_flyby(ms):
    t = hms(ms)
    return any(a <= t <= b for a, b in FLYBYS)


def load_manifest(h):
    m = json.load(open(os.path.join(MANI, f"{DEV}_{h}.json")))
    b = sorted(m["bursts"], key=lambda x: (x["captured_ms"], x["seq"]))
    cms = [x["captured_ms"] for x in b]
    cum = [0]
    for x in b:
        cum.append(cum[-1] + x["samples"])
    sr = int(m.get("sample_rate") or SR16)
    starts = [c / sr for c in cum[:-1]]          # flac offset (s) of each burst
    return cms, starts, sr


def pass_ganon():
    sys.path.insert(0, PKG)
    from ganon_cli_v4 import GanonDetector
    det = GanonDetector(config=f"{PKG}/ganon_config_8.2s.json",
        detection_config=os.path.join(HERE, "cascade_stage1_0.0.json"),
        template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)
    bursts = {}   # captured_ms -> {"s1": max prob_tp_stage1, "corr": max corr}
    for h in HOURS:
        flac = os.path.join(RAW, f"{DEV}_{h}.flac")
        cms, starts, sr = load_manifest(h)
        hour_dur = starts[-1] + 5
        c = 0.0
        while c < hour_dur:
            raw = subprocess.run(
                ["ffmpeg", "-v", "error", "-ss", f"{c:.3f}", "-t", f"{CHUNK_S:.3f}",
                 "-i", flac, "-f", "s16le", "-ac", "1", "-ar", str(SR8), "-"],
                capture_output=True).stdout
            pcm = np.frombuffer(raw, np.int16)
            if pcm.size >= SR8 * 9:              # need >= ~8.2s
                r = det.detect(pcm, SR8)
                for cand in (r.get("candidates") or []):
                    goff = c + float(cand.start_seconds)      # flac offset of the hit
                    i = bisect.bisect_right(starts, goff) - 1
                    if i < 0:
                        continue
                    ms = cms[i]
                    s1 = float(getattr(cand, "prob_tp_stage1", 0) or 0)
                    cr = float(getattr(cand, "correlation", 0) or 0)
                    rec = bursts.setdefault(ms, {"s1": 0.0, "corr": 0.0,
                                                 "hour": h, "off": starts[i]})
                    rec["s1"] = max(rec["s1"], s1); rec["corr"] = max(rec["corr"], cr)
            c += CHUNK_S
        print(f"  hour {h}: {sum(1 for k in bursts if load_hour(k)==h)} hit-bursts so far", flush=True)
    out = [{"captured_ms": ms, **v, "ae": None} for ms, v in sorted(bursts.items())]
    json.dump(out, open(RAWJSON, "w"), indent=1)
    print(f"GANON pass: {len(out)} candidate-bearing bursts -> {RAWJSON}")


def load_hour(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).hour


def pass_ae():
    sys.path.insert(0, "/Users/josephwehlen/dev/yamnet-drone-detector")
    from drone_detector import DroneDetector
    det = DroneDetector(model_path="/Users/josephwehlen/dev/yamnet-drone-detector/models/drone_classifier_binary.keras",
                        threshold=0.0)
    rows = json.load(open(RAWJSON))
    man = {h: load_manifest(h) for h in HOURS}
    for r in rows:
        h = load_hour(r["captured_ms"]); flac = os.path.join(RAW, f"{DEV}_{h}.flac")
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{r['off']:.3f}", "-t", "5",
             "-i", flac, "-f", "s16le", "-ac", "1", "-ar", str(SR16), "-"],
            capture_output=True).stdout
        r["ae"] = round(float(det.detect(np.frombuffer(raw, np.int16), SR16)["confidence"]), 4)
    json.dump(rows, open(RAWJSON, "w"), indent=1)
    print(f"AE pass: scored {len(rows)} bursts")


def pass_csv():
    rows = json.load(open(RAWJSON))
    AE_GATES = [("off", -1.0), ("0.5", 0.5), ("0.1", 0.1)]
    S1 = [0.1, 0.0]
    out = os.path.join(HERE, "_p7_scan.csv")
    n = 0
    with open(out, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["datetime_utc", "ae_gate", "ganon_stage1", "ae_score",
                    "ganon_stage1_prob", "ganon_corr", "in_flyby"])
        for r in sorted(rows, key=lambda x: x["captured_ms"]):
            ae = r["ae"] if r["ae"] is not None else 0.0
            for gate_lbl, gate in AE_GATES:
                if ae < gate:
                    continue                       # AE gate blocks this burst
                for s1 in S1:
                    if r["s1"] < s1:
                        continue                   # GANON doesn't fire at this stage1
                    w.writerow([hms(r["captured_ms"]) + "Z", gate_lbl, s1,
                                round(ae, 3), round(r["s1"], 3), round(r["corr"], 3),
                                int(in_flyby(r["captured_ms"]))])
                    n += 1
    print(f"wrote {out}: {n} hit-rows across 6 variations")


if __name__ == "__main__":
    {"ganon": pass_ganon, "ae": pass_ae, "csv": pass_csv}[sys.argv[1]]()
