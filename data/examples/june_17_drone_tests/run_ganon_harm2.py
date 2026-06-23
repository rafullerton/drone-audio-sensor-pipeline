#!/usr/bin/env python3
"""Run GANON cascade with harmonic_requirement=2 and tp_model_stage1_threshold=0.0
over the flyby dataset, emitting one JSON line per chunk (same schema as
run_cascade.py: ver, chunk, off_s, fired, corr, ProbTPStage1, ProbTPStage2).

Setting threshold=0.0 captures ALL candidates that pass the harmonic+correlation
gate with their Stage1 probs, so the JSONL can be re-thresholded offline at any
value (0.5, 0.4, 0.3, 0.2, 0.1) without re-running the model.

Output: argos-shaw-sh{096,081,099}.ganon_harm2.jsonl

Run with the ganon-v4 venv:
  /Users/josephwehlen/dev/ganon-v4/.venv-cli/bin/python run_ganon_harm2.py
"""
from __future__ import annotations
import json, os, subprocess, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
PKG = os.path.join(REPO, "validator", "ganon_v4_pkg")
sys.path.insert(0, PKG)
SR, CHUNK_S, VER = 8000, 5, "ganon-harm2"
CLIPS = ["argos-shaw-sh096", "argos-shaw-sh081", "argos-shaw-sh099"]
HARMONIC_REQUIREMENT = 2


def read_flac(path: str) -> np.ndarray:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
        capture_output=True).stdout
    return np.frombuffer(raw, np.int16)


def main():
    from ganon_cli_v4 import GanonDetector

    # Build 5s chunking config
    cfg5 = os.path.join(HERE, "ganon_config_5s.json")
    if not os.path.exists(cfg5):
        base = json.load(open(os.path.join(PKG, "ganon_config_8.2s.json")))
        base["template_chunking"]["chunk_duration_seconds"] = float(CHUNK_S)
        json.dump(base, open(cfg5, "w"), indent=2)

    # Build relaxed detection config: harm=2, stage1 threshold=0 (capture all candidates)
    det_cfg = json.load(open(os.path.join(PKG, "cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json")))
    det_cfg["harmonic_requirement"] = HARMONIC_REQUIREMENT
    det_cfg["tp_model_stage1_threshold"] = 0.0
    det_cfg["tp_model_stage2_threshold"] = 0.0
    harm2_cfg_path = "/tmp/cascade_harm2.json"
    json.dump(det_cfg, open(harm2_cfg_path, "w"), indent=2)

    det = GanonDetector(
        config=cfg5,
        detection_config=harm2_cfg_path,
        template_bank=os.path.join(PKG, "templates_shaw_drones_2temps.npz"),
        module_root=PKG)

    g = json.load(open(os.path.join(HERE, "ground_truth.json")))
    for slug in CLIPS:
        pcm = read_flac(os.path.join(HERE, f"{slug}.flac"))
        n = len(pcm) // (CHUNK_S * SR)
        r = det.detect(pcm, SR)
        by_chunk: dict = {}
        for c in (r.get("candidates") or []):
            i = int(c.chunk_idx)
            if i not in by_chunk or (by_chunk[i].prob_tp_stage1 is None and c.prob_tp_stage1 is not None):
                by_chunk[i] = c
        fired_count = 0
        with open(os.path.join(HERE, f"{slug}.ganon_harm2.jsonl"), "w") as fh:
            for i in range(n):
                c = by_chunk.get(i)
                if c is not None:
                    fired_count += 1
                    s1 = None if c.prob_tp_stage1 is None else round(float(c.prob_tp_stage1), 6)
                    s2 = None if c.prob_tp_stage2 is None else round(float(c.prob_tp_stage2), 6)
                    rec = {"ver": VER, "chunk": i, "off_s": i * CHUNK_S, "fired": True,
                           "corr": round(float(c.correlation), 4),
                           "ProbTPStage1": s1, "ProbTPStage2": s2}
                else:
                    rec = {"ver": VER, "chunk": i, "off_s": i * CHUNK_S, "fired": False,
                           "corr": 0.0, "ProbTPStage1": None, "ProbTPStage2": None}
                fh.write(json.dumps(rec) + "\n")
        print(f"{slug}: {n} chunks, {fired_count} candidates (harm={HARMONIC_REQUIREMENT}, s1>=0.0)", flush=True)
    print("done — re-threshold with sweep_thresholds_harm2.py")


if __name__ == "__main__":
    main()
