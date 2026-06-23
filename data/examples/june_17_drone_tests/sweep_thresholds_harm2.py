#!/usr/bin/env python3
"""Score GANON (harm=2) and Angels Envy (YAMNet) across five probability
thresholds using pre-computed per-chunk JSONL files.

GANON source  : argos-shaw-sh{096,081,099}.ganon_harm2.jsonl (ProbTPStage1)
AE/YAMNet src : argos-shaw-sh{096,081,099}.ae.jsonl          (drone_score)

Output        : threshold_sweep_harm2.json

Schema matches detector_comparison.json exactly (same key names) with two
additions per entry: "threshold" and "precision_pct".  Existing tooling that
reads the original keys is unaffected.

Run with any Python 3:
  python3 sweep_thresholds_harm2.py
"""
from __future__ import annotations
import json, os

HERE = os.path.dirname(os.path.abspath(__file__))
SENSORS = ["argos-shaw-sh096", "argos-shaw-sh081", "argos-shaw-sh099"]
THRESHOLDS = [0.5, 0.4, 0.3, 0.2, 0.1]
MARGIN = 5  # seconds either side of flyby counted as in-window
CHUNK_S = 5


def score_detector(jsonl_key: str, score_field: str, threshold: float,
                   g: dict) -> dict:
    """Score one detector at one threshold against ground truth.

    jsonl_key  : file suffix before '.jsonl' (e.g. 'ganon_harm2', 'ae')
    score_field: field name in each JSONL row that holds the probability score
    threshold  : fire if score >= threshold (or fired=True already stored for AE)
    g          : parsed ground_truth.json
    """
    tot_chunks = tot_fired = fp = in_chunks = 0
    flybys_total = flybys_hit = 0
    per_sensor: dict = {}

    for slug in SENSORS:
        path = os.path.join(HERE, f"{slug}.{jsonl_key}.jsonl")
        if not os.path.exists(path):
            print(f"  WARNING: {os.path.basename(path)} not found — skipping {slug}")
            continue
        rows = [json.loads(line) for line in open(path)]

        # Build in-flyby offset set (with margin)
        sv = g["sensors"][slug.upper()]
        wins = sv["flybys"]
        inwin: set[int] = set()
        for f in wins:
            lo = int(f["off_start_s"]) - MARGIN
            hi = int(f["off_end_s"]) + MARGIN
            for off in range(max(0, lo // CHUNK_S * CHUNK_S), hi + CHUNK_S, CHUNK_S):
                inwin.add(off)

        # Apply threshold: a chunk fires if its score >= threshold
        fired_at_thr: dict[int, bool] = {}
        for r in rows:
            score = r.get(score_field)
            fires = (score is not None) and (score >= threshold)
            fired_at_thr[r["off_s"]] = fires

        s_fired = sum(1 for v in fired_at_thr.values() if v)
        s_fp = sum(1 for off, v in fired_at_thr.items() if v and off not in inwin)
        s_hit = sum(
            1 for f in wins
            if any(fired_at_thr.get(off, False)
                   for off in range(int(f["off_start_s"]) // CHUNK_S * CHUNK_S - MARGIN,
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

        # GANON harm=2
        key_g = f"ganon_harm2_{thr_str}"
        entry_g = score_detector("ganon_harm2", "ProbTPStage1", thr, g)
        entry_g["label"] = f"GANON cascade (harm=2, s1>={thr})"
        entry_g["harmonic_requirement"] = 2
        entry_g["score_source"] = "ProbTPStage1"
        out[key_g] = entry_g

        # Angels Envy / YAMNet
        key_ae = f"ae_{thr_str}"
        entry_ae = score_detector("ae", "drone_score", thr, g)
        entry_ae["label"] = f"Angels Envy YAMNet (drone_score>={thr})"
        entry_ae["harmonic_requirement"] = None
        entry_ae["score_source"] = "drone_score"
        out[key_ae] = entry_ae

    json.dump(out, open(os.path.join(HERE, "threshold_sweep_harm2.json"), "w"), indent=2)

    # --- print comparison table ---
    print(f"\n{'Detector / threshold':<44} {'Recall':>7} {'Prec':>7} {'FPR':>7} {'Detections':>11}")
    print("-" * 80)
    for thr in THRESHOLDS:
        thr_str = f"{thr:.1f}".replace(".", "p")
        for key, tag in [(f"ganon_harm2_{thr_str}", "GANON harm=2"),
                         (f"ae_{thr_str}",          "AE/YAMNet  ")]:
            e = out[key]
            label = f"{tag}  thr={thr}"
            print(f"  {label:<42} {e['recall_pct']:>6.1f}%  {e['precision_pct']:>6.1f}%"
                  f"  {e['fp_rate_pct']:>6.2f}%  {e['fired_chunks']:>10}")
        print()

    best_key = _best_operating_point(out)
    if best_key:
        e = out[best_key]
        print(f"Best operating point: {best_key}")
        print(f"  recall={e['recall_pct']}%  precision={e['precision_pct']}%"
              f"  FPR={e['fp_rate_pct']}%  detections={e['fired_chunks']}")

    print(f"\nWrote threshold_sweep_harm2.json")


def _best_operating_point(out: dict) -> str | None:
    """Simple heuristic: highest F1 = 2*P*R/(P+R) among GANON entries."""
    best_key, best_f1 = None, -1.0
    for key, e in out.items():
        if not key.startswith("ganon_harm2_"):
            continue
        p = e["precision_pct"] / 100.0
        r = e["recall_pct"] / 100.0
        f1 = 2 * p * r / (p + r) if (p + r) > 0 else 0.0
        if f1 > best_f1:
            best_f1, best_key = f1, key
    return best_key


if __name__ == "__main__":
    main()
