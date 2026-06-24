#!/usr/bin/env python3
"""Same as sweep_thresholds_harm2_10s.py but for the 8.2 s chunk GANON run.

Chunk offsets are floats (0.0, 8.2, 16.4 ...) so flyby matching is done by
interval overlap rather than grid stepping.

Source : argos-shaw-sh{096,081,099}.ganon_harm2_8s.jsonl (ProbTPStage1)
Output : threshold_sweep_harm2_8s.json

Run with any Python 3:
  python3 sweep_thresholds_harm2_8s.py
"""
from __future__ import annotations
import json, os, datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
SENSORS = ["argos-shaw-sh096", "argos-shaw-sh081", "argos-shaw-sh099"]
THRESHOLDS = [0.5, 0.4, 0.3, 0.2, 0.1]
MARGIN = 5.0
CHUNK_S = 8.2


def in_any_flyby(off_s: float, wins: list, margin: float) -> bool:
    chunk_lo = off_s - margin
    chunk_hi = off_s + CHUNK_S + margin
    return any(chunk_hi > f["off_start_s"] and chunk_lo < f["off_end_s"] for f in wins)


def flyby_hit(f: dict, fired_map: list[tuple[float, bool]], margin: float) -> bool:
    """True if any fired chunk overlaps this flyby window (with margin)."""
    fly_lo = f["off_start_s"] - margin
    fly_hi = f["off_end_s"] + margin
    return any(fired and (off_s + CHUNK_S > fly_lo) and (off_s < fly_hi)
               for off_s, fired in fired_map)


def matching_flyby(off_s: float, wins: list, margin: float) -> dict | None:
    """Return the flyby dict this chunk overlaps (with margin), or None."""
    fly_lo_s = off_s - margin
    fly_hi_s = off_s + CHUNK_S + margin
    for f in wins:
        if fly_hi_s > f["off_start_s"] and fly_lo_s < f["off_end_s"]:
            return f
    return None


def score_detector(jsonl_key: str, score_field: str, threshold: float, g: dict) -> dict:
    tot_chunks = tot_fired = fp = in_chunks = 0
    flybys_total = flybys_hit = 0
    per_sensor: dict = {}
    detections: list = []  # per-fired-chunk GT-annotated records

    for slug in SENSORS:
        path = os.path.join(HERE, f"{slug}.{jsonl_key}.jsonl")
        if not os.path.exists(path):
            print(f"  WARNING: {os.path.basename(path)} not found — skipping {slug}")
            continue
        rows = [json.loads(line) for line in open(path)]
        sv = g["sensors"][slug.upper()]
        wins = sv["flybys"]
        clip_start = dt.datetime.strptime(
            f"2026-06-17 {sv['clip_start_utc']}", "%Y-%m-%d %H:%M:%S"
        ).replace(tzinfo=dt.timezone.utc)

        fired_map = []
        for r in rows:
            score = r.get(score_field)
            fires = (score is not None) and (score >= threshold)
            fired_map.append((r["off_s"], fires))
            if fires:
                fb = matching_flyby(r["off_s"], wins, MARGIN)
                chunk_utc = (clip_start + dt.timedelta(seconds=r["off_s"])).strftime("%H:%M:%S")
                detections.append({
                    "sensor": slug,
                    "chunk": r["chunk"],
                    "off_s": r["off_s"],
                    "chunk_utc": chunk_utc,
                    "corr": r.get("corr"),
                    "ProbTPStage1": r.get("ProbTPStage1"),
                    "has_gt": fb is not None,
                    "gt_flyby_utc": fb["start"] if fb else None,
                    "gt_max_alt_ft": fb["max_alt_ft"] if fb else None,
                })

        s_fired = sum(1 for _, v in fired_map if v)
        s_in = sum(1 for r in rows if in_any_flyby(r["off_s"], wins, MARGIN))
        s_fp = sum(1 for r, (off_s, v) in zip(rows, fired_map)
                   if v and not in_any_flyby(off_s, wins, MARGIN))
        s_hit = sum(1 for f in wins if flyby_hit(f, fired_map, MARGIN))

        per_sensor[slug] = {
            "chunks": len(rows), "fired": s_fired, "fp": s_fp,
            "flybys": len(wins), "flybys_hit": s_hit,
        }
        tot_chunks += len(rows)
        tot_fired += s_fired
        fp += s_fp
        in_chunks += s_in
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
        "detections": sorted(detections, key=lambda d: (d["sensor"], d["off_s"])),
    }


def main():
    g = json.load(open(os.path.join(HERE, "ground_truth.json")))
    out: dict = {}

    for thr in THRESHOLDS:
        thr_str = f"{thr:.1f}".replace(".", "p")
        key = f"ganon_harm2_8s_{thr_str}"
        entry = score_detector("ganon_harm2_8s", "ProbTPStage1", thr, g)
        entry["label"] = f"GANON cascade (harm=2, 8.2s, s1>={thr})"
        entry["harmonic_requirement"] = 2
        entry["score_source"] = "ProbTPStage1"
        out[key] = entry

    json.dump(out, open(os.path.join(HERE, "threshold_sweep_harm2_8s.json"), "w"), indent=2)

    print(f"\n{'Threshold':<12} {'Recall':>7} {'Prec':>7} {'FPR':>7} {'Detections':>11}")
    print("-" * 48)
    for thr in THRESHOLDS:
        thr_str = f"{thr:.1f}".replace(".", "p")
        e = out[f"ganon_harm2_8s_{thr_str}"]
        print(f"  thr={thr}     {e['recall_pct']:>6.1f}%  {e['precision_pct']:>6.1f}%"
              f"  {e['fp_rate_pct']:>6.2f}%  {e['fired_chunks']:>10}")

    print(f"\nWrote threshold_sweep_harm2_8s.json")


if __name__ == "__main__":
    main()
