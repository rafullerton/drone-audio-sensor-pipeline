#!/usr/bin/env python3
"""Run the GANON ganon-v6p cascade (ORIGINAL stage1=0.98 / stage2=0.00 config)
over each flyby-dataset clip in 5 s chunks, emitting one JSON line per chunk:

  {"ver","chunk","off_s","fired","corr","ProbTPStage1","ProbTPStage2"}

The whole clip is fed to detect() once (template_chunking at 5 s), so a single
amortized process pool scores every chunk — orders of magnitude faster than a
pool spawn per chunk. Non-firing chunks (no correlation candidate) are emitted
with fired=false / corr=0 / null stage probs.

Run with the ganon-v4 venv:
  /Users/josephwehlen/dev/ganon-v4/.venv-cli/bin/python run_cascade.py
"""
from __future__ import annotations
import json, os, subprocess, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
PKG = os.path.join(REPO, "validator", "ganon_v4_pkg")
sys.path.insert(0, PKG)
SR = 8000
CHUNK_S = 5
VER = "ganon-v6p-cascade"
CLIPS = ["argos-shaw-sh096", "argos-shaw-sh081", "argos-shaw-sh099"]


def read_flac(path: str) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
        capture_output=True).stdout
    return np.frombuffer(raw, np.int16)


def main():
    from ganon_cli_v4 import GanonDetector
    cfg5 = os.path.join(HERE, "ganon_config_5s.json")
    if not os.path.exists(cfg5):
        base = json.load(open(os.path.join(PKG, "ganon_config_8.2s.json")))
        base["template_chunking"]["chunk_duration_seconds"] = float(CHUNK_S)
        json.dump(base, open(cfg5, "w"), indent=2)
    det = GanonDetector(
        config=cfg5,
        detection_config=os.path.join(PKG, "cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json"),
        template_bank=os.path.join(PKG, "templates_shaw_drones_2temps.npz"),
        module_root=PKG)

    summary = {}
    for slug in CLIPS:
        pcm = read_flac(os.path.join(HERE, f"{slug}.flac"))
        n_chunks = len(pcm) // (CHUNK_S * SR)
        r = det.detect(pcm, SR)
        by_chunk = {}
        for c in (r.get("candidates") or []):
            i = int(c.chunk_idx)
            # keep the candidate carrying TP probs (else first seen) per chunk
            if i not in by_chunk or (by_chunk[i].prob_tp is None and c.prob_tp is not None):
                by_chunk[i] = c
        out = os.path.join(HERE, f"{slug}.cascade.jsonl")
        fired = 0
        with open(out, "w") as fh:
            for i in range(n_chunks):
                c = by_chunk.get(i)
                if c is not None:
                    fired += 1
                    s1 = None if c.prob_tp_stage1 is None else round(float(c.prob_tp_stage1), 6)
                    s2 = None if c.prob_tp_stage2 is None else round(float(c.prob_tp_stage2), 6)
                    rec = {"ver": VER, "chunk": i, "off_s": i * CHUNK_S, "fired": True,
                           "corr": round(float(c.correlation), 4),
                           "ProbTPStage1": s1, "ProbTPStage2": s2}
                else:
                    rec = {"ver": VER, "chunk": i, "off_s": i * CHUNK_S, "fired": False,
                           "corr": 0.0, "ProbTPStage1": None, "ProbTPStage2": None}
                fh.write(json.dumps(rec) + "\n")
        summary[slug] = {"chunks": n_chunks, "fired": fired, "jsonl": os.path.basename(out)}
        print(f"{slug}: {n_chunks} chunks, {fired} fired -> {os.path.basename(out)}", flush=True)
    json.dump(summary, open(os.path.join(HERE, "cascade_run_summary.json"), "w"), indent=2)
    print("done")


if __name__ == "__main__":
    main()
