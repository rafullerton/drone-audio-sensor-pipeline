#!/usr/bin/env python3
"""Same as sweep_thresholds_harm2.py but for the 10 s chunk GANON run.

Source : argos-shaw-sh{096,081,099}.ganon_harm2_10s.jsonl (ProbTPStage1)
Output : threshold_sweep_harm2_10s.json

Run with any Python 3:
  python3 sweep_thresholds_harm2_10s.py
"""
from __future__ import annotations
import json, os

HERE = os.path.dirname(os.path.abspath(__file__))
SENSORS = ["argos-shaw-sh096", "argos-shaw-sh081", "argos-shaw-sh099"]
THRESHOLDS = [0.5, 0.4, 0.3, 0.2, 0.1]
MARGIN = 5   # seconds either side of flyby counted as in-window
CHUNK_S = 10


def score_detector(jsonl_key: str, score_field: str, threshold: float,
                   g: dict) -> dict:
    tot_chunks = tot_fired = fp = in_chunks = 0
    flybys_total = flybys_hit = 0
    per_sensor: dict = {}

    for slug in SENSORS:
        path = os.path.join(HERE, f"{slug}.{jsonl_key}.jsonl")
        if not os.path.exists(path):
            print(f"  WARNING: {os.path.basename(path)} not found — skipping {slug}")
            continue
        rows = [json.loads(line) for line in open(path)]

        sv = g["sensors"][slug.upper()]
        wins = sv["flybys"]
        inwin: set[int] = set()
        for f in wins:
            lo = int(f["off_start_s"]) - MARGIN
            hi = int(f["off_end_s"]) + MARGIN
            for off in range(max(0, lo // CHUNK_S * CHUNK_S), hi + CHUNK_S, CHUNK_S):
                inwin.add(off)

        fired_at_thr: dict[int, bool] = {}
        for r in rows:
            score = r.get(score_field)
            fired_at_thr[r["off_s"]] = (score is not None) and (score >= threshold)

        s_fired = sum(1 for v in fired_at_thr.values() if v)
        s_fp = sum(1 for off, v in fired_at_thr.items() if v and off not in inwin)
        s_hit = sum(
            1 for f in wins
            if any(fired_at_thr.get(off, False)
                   for off in range(((int(f["off_start_s"]) - MARGIN) // CHUNK_S) * CHUNK_S,
                                    int(f["off_end_s"]) + MARGIN + CHUNK_S, CHUNK_S))
        )
        per_sensor[slug] = {
            "chunks": len(rows), "fired": s_fired, "fp": s_fp,
            "flybys": len(wins), "flybys_hit": s_hit,
        }
        tot_chunks += len(rows)
        tot_fired += s_fired
        fp += s_fp
        in_chunks += sum(1 for r in rows if r["off_s"] in inwin)
        flybys_total += len(wins)
        flybys_hit += s_hit

    out_chunks = tot_chunks - in_chunks
    tp_chunks = tot_fired - fp
    recall_pct = round(100 * flybys_hit / flybys_total, 1) if flybys_total else 0.0
    fp_rate_pct = round(100 * fp / out_chunks, 2) if out_chunks else 0.0
    precision_pct = round(100 * tp_chunks / tot_fired, 1) if tot_fired else 0.0

    return {
        "threshold": threshold,
        "chunk_seconds": CHUNK_S,
        "flybys_total": flybys_total,
        "flybys_hit": flybys_hit,
        "recall_pct": recall_pct,
        "fired_chunks": tot_fired,
        "fp_chunks": fp,
        "fp_rate_pct": fp_rate_pct,
        "precision_pct": precision_pct,
        "per_sensor": per_sensor,
    }


def main():
    g = json.load(open(os.path.join(HERE, "ground_truth.json")))
    out: dict = {}

    for thr in THRESHOLDS:
        thr_str = f"{thr:.1f}".replace(".", "p")
        key = f"ganon_harm2_10s_{thr_str}"
        entry = score_detector("ganon_harm2_10s", "ProbTPStage1", thr, g)
        entry["label"] = f"GANON cascade (harm=2, 10s, s1>={thr})"
        entry["harmonic_requirement"] = 2
        entry["score_source"] = "ProbTPStage1"
        out[key] = entry

    json.dump(out, open(os.path.join(HERE, "threshold_sweep_harm2_10s.json"), "w"), indent=2)

    print(f"\n{'Threshold':<12} {'Recall':>7} {'Prec':>7} {'FPR':>7} {'Detections':>11}")
    print("-" * 48)
    for thr in THRESHOLDS:
        thr_str = f"{thr:.1f}".replace(".", "p")
        e = out[f"ganon_harm2_10s_{thr_str}"]
        print(f"  thr={thr}     {e['recall_pct']:>6.1f}%  {e['precision_pct']:>6.1f}%"
              f"  {e['fp_rate_pct']:>6.2f}%  {e['fired_chunks']:>10}")

    print(f"\nWrote threshold_sweep_harm2_10s.json")


if __name__ == "__main__":
    main()
