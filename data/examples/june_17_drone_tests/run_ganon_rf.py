#!/usr/bin/env python3
"""Run the ORIGINAL (legacy) GANON with the single-stage RandomForest TP/FP model
over the flyby dataset, separate output:

  detection_config = drone_8.2WAV.json
    tp_model_bundle_path = models/ganon_tp_fp_model_2026_04_16T0726Z.joblib (RF)
    tp_model_threshold   = 0.6

Per-chunk JSONL: {ver:"ganon-rf", chunk, off_s, fired, corr, ProbTP}. Same
5 s-chunk full-clip approach as run_cascade.py.
  /Users/josephwehlen/dev/ganon-v4/.venv-cli/bin/python run_ganon_rf.py
"""
from __future__ import annotations
import json, os, subprocess, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
PKG = os.path.join(REPO, "validator", "ganon_v4_pkg")
sys.path.insert(0, PKG)
SR, CHUNK_S, VER = 8000, 5, "ganon-rf"
CLIPS = ["argos-shaw-sh096", "argos-shaw-sh081", "argos-shaw-sh099"]


def read_flac(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "s16le",
                          "-ac", "1", "-ar", str(SR), "-"], capture_output=True).stdout
    return np.frombuffer(raw, np.int16)


def main():
    from ganon_cli_v4 import GanonDetector
    cfg5 = os.path.join(HERE, "ganon_config_5s.json")  # written by run_cascade.py
    if not os.path.exists(cfg5):
        base = json.load(open(os.path.join(PKG, "ganon_config_8.2s.json")))
        base["template_chunking"]["chunk_duration_seconds"] = float(CHUNK_S)
        json.dump(base, open(cfg5, "w"), indent=2)
    det = GanonDetector(
        config=cfg5,
        detection_config=os.path.join(PKG, "drone_8.2WAV.json"),  # legacy RF
        template_bank=os.path.join(PKG, "templates_shaw_drones_2temps.npz"),
        module_root=PKG)
    g = json.load(open(os.path.join(HERE, "ground_truth.json")))
    perfly = []
    for slug in CLIPS:
        pcm = read_flac(os.path.join(HERE, f"{slug}.flac"))
        n = len(pcm) // (CHUNK_S * SR)
        r = det.detect(pcm, SR)
        by_chunk = {}
        for c in (r.get("candidates") or []):
            i = int(c.chunk_idx)
            if i not in by_chunk or (by_chunk[i].prob_tp is None and c.prob_tp is not None):
                by_chunk[i] = c
        fired = 0
        with open(os.path.join(HERE, f"{slug}.ganon_rf.jsonl"), "w") as fh:
            for i in range(n):
                c = by_chunk.get(i)
                if c is not None:
                    fired += 1
                    pt = None if c.prob_tp is None else round(float(c.prob_tp), 6)
                    rec = {"ver": VER, "chunk": i, "off_s": i * CHUNK_S, "fired": True,
                           "corr": round(float(c.correlation), 4), "ProbTP": pt}
                else:
                    rec = {"ver": VER, "chunk": i, "off_s": i * CHUNK_S, "fired": False,
                           "corr": 0.0, "ProbTP": None}
                fh.write(json.dumps(rec) + "\n")
        # per-flyby: any candidate within window?
        sv = g["sensors"][slug.upper()]
        for f in sv["flybys"]:
            lo = int(f["off_start_s"] // 5); hi = int(f["off_end_s"] // 5) + 1
            hit = [by_chunk[i] for i in range(lo, hi) if i in by_chunk]
            perfly.append({"sensor": slug, "flyby_utc": f["start"], "max_alt_ft": f["max_alt_ft"],
                           "fired": bool(hit),
                           "corr": round(max((c.correlation for c in hit), default=0.0), 4)})
        print(f"{slug}: {n} chunks, {fired} fired", flush=True)
    json.dump(perfly, open(os.path.join(HERE, "ganon_rf_perflyby.json"), "w"), indent=2)
    print("done")


if __name__ == "__main__":
    main()
