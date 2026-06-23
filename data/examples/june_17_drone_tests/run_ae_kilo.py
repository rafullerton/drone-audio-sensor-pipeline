#!/usr/bin/env python3
"""Score the flyby dataset with the two LEARNED detectors, separate output each:

  - Angels Envy (YAMNet + binary head)  -> <slug>.ae.jsonl   {ver,chunk,off_s,fired,drone_score}
  - Kilo Lani v9 (spectrogram CNN)       -> <slug>.kilo.jsonl {ver,chunk,off_s,fired,score}

5 s chunk grid (same as the cascade run). fired = score >= the deployed gate
(AE 0.50, Kilo 0.55). Also writes {ae,kilo}_perflyby.json: max score per
(flyby, sensor). Run with the TF venv:
  /Users/josephwehlen/dev/yamnet-drone-detector/.venv/bin/python run_ae_kilo.py
"""
from __future__ import annotations
import json, os, subprocess, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO, "detector", "src"))
sys.path.insert(0, os.path.join(REPO, "validator", "src"))
SR = 8000
CHUNK = 5 * SR
AE_THR, KILO_THR = 0.5, 0.55
CLIPS = ["argos-shaw-sh096", "argos-shaw-sh081", "argos-shaw-sh099"]


def read_flac(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "s16le",
                          "-ac", "1", "-ar", str(SR), "-"], capture_output=True).stdout
    return np.frombuffer(raw, np.int16)


def main():
    from detector.models.angels_envy import AngelsEnvy
    from validator.kilo_validator import KiloValidator
    ae = AngelsEnvy(os.path.join(REPO, "detector/models/drone_classifier_binary.keras"), 16000)
    kilo = KiloValidator(os.path.join(REPO, "validator/models/Kilo_Lani_v9_APR202026.keras"),
                         threshold=KILO_THR, mu=-14.0, sigma=8.5, method="mean",
                         target_rate=SR, norm="per_clip_mean")
    g = json.load(open(os.path.join(HERE, "ground_truth.json")))
    ae_fly, kilo_fly = [], []
    for slug in CLIPS:
        pcm = read_flac(os.path.join(HERE, f"{slug}.flac"))
        n = len(pcm) // CHUNK
        ae_scores = np.zeros(n, dtype=np.float32)
        kilo_scores = np.zeros(n, dtype=np.float32)
        # AE in batches (amortize the head predict)
        B = 64
        for s in range(0, n, B):
            items = [(pcm[i * CHUNK:(i + 1) * CHUNK], SR) for i in range(s, min(s + B, n))]
            for j, fr in enumerate(ae.score_batch(items)):
                ae_scores[s + j] = fr.drone_score
        # Kilo per chunk
        for i in range(n):
            kilo_scores[i] = kilo.validate(pcm[i * CHUNK:(i + 1) * CHUNK], SR).correlation
        # write per-chunk JSONL
        for det, ver, scores, thr in [("ae", "angels-envy", ae_scores, AE_THR),
                                       ("kilo", "kilo-lani-v9", kilo_scores, KILO_THR)]:
            key = "drone_score" if det == "ae" else "score"
            with open(os.path.join(HERE, f"{slug}.{det}.jsonl"), "w") as fh:
                for i in range(n):
                    fh.write(json.dumps({"ver": ver, "chunk": i, "off_s": i * 5,
                        "fired": bool(scores[i] >= thr), key: round(float(scores[i]), 4)}) + "\n")
        # per-flyby max score
        sv = g["sensors"][slug.upper()]
        for f in sv["flybys"]:
            lo = int(f["off_start_s"] // 5); hi = int(f["off_end_s"] // 5) + 1
            amax = float(ae_scores[lo:hi].max()) if hi > lo else 0.0
            kmax = float(kilo_scores[lo:hi].max()) if hi > lo else 0.0
            ae_fly.append({"sensor": slug, "flyby_utc": f["start"], "max_alt_ft": f["max_alt_ft"],
                           "max_drone_score": round(amax, 4), "fired": bool(amax >= AE_THR)})
            kilo_fly.append({"sensor": slug, "flyby_utc": f["start"], "max_alt_ft": f["max_alt_ft"],
                             "max_score": round(kmax, 4), "fired": bool(kmax >= KILO_THR)})
        af = sum(1 for x in ae_fly if x["sensor"] == slug and x["fired"])
        kf = sum(1 for x in kilo_fly if x["sensor"] == slug and x["fired"])
        nfly = len(sv["flybys"])
        print(f"{slug}: {n} chunks | AE fired {int((ae_scores>=AE_THR).sum())} chunks, "
              f"{af}/{nfly} flybys | Kilo fired {int((kilo_scores>=KILO_THR).sum())} chunks, "
              f"{kf}/{nfly} flybys", flush=True)
    json.dump(ae_fly, open(os.path.join(HERE, "ae_perflyby.json"), "w"), indent=2)
    json.dump(kilo_fly, open(os.path.join(HERE, "kilo_perflyby.json"), "w"), indent=2)
    print("done")


if __name__ == "__main__":
    main()
