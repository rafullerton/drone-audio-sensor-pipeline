#!/usr/bin/env python3
"""Roll up every detector's per-chunk JSONL vs the known flybys: per-flyby recall
and out-of-window false-positive rate. Emits detector_comparison.json."""
import json, os, glob

HERE = os.path.dirname(os.path.abspath(__file__))
SENSORS = ["argos-shaw-sh096", "argos-shaw-sh081", "argos-shaw-sh099"]
DETS = {"cascade": "ganon-v6p cascade (s1=0.98)", "ganon_rf": "GANON + RandomForest (0.6)",
        "kilo": "Kilo Lani v9 (mean>=0.55)", "ae": "Angels Envy (>=0.50)"}
MARGIN = 5  # +/- seconds counted as "in flyby"

g = json.load(open(os.path.join(HERE, "ground_truth.json")))
out = {}
for det, label in DETS.items():
    tot_chunks = tot_fired = fp = in_chunks = 0
    flybys_total = flybys_hit = 0
    per_sensor = {}
    for slug in SENSORS:
        path = os.path.join(HERE, f"{slug}.{det}.jsonl")
        if not os.path.exists(path):
            continue
        rows = [json.loads(l) for l in open(path)]
        fired = {r["off_s"]: r["fired"] for r in rows}
        wins = g["sensors"][slug.upper()]["flybys"]
        # mark in-flyby chunk offsets
        inwin = set()
        for f in wins:
            lo = int(f["off_start_s"]) - MARGIN
            hi = int(f["off_end_s"]) + MARGIN
            for off in range(max(0, lo // 5 * 5), hi + 5, 5):
                inwin.add(off)
        s_fired = sum(1 for r in rows if r["fired"])
        s_fp = sum(1 for r in rows if r["fired"] and r["off_s"] not in inwin)
        s_hit = sum(1 for f in wins if any(
            fired.get(off, False) for off in range(int(f["off_start_s"]) // 5 * 5 - MARGIN,
                                                   int(f["off_end_s"]) + MARGIN + 5, 5)))
        per_sensor[slug] = {"chunks": len(rows), "fired": s_fired, "fp": s_fp,
                            "flybys": len(wins), "flybys_hit": s_hit}
        tot_chunks += len(rows); tot_fired += s_fired; fp += s_fp
        in_chunks += sum(1 for r in rows if r["off_s"] in inwin)
        flybys_total += len(wins); flybys_hit += s_hit
    out_chunks = tot_chunks - in_chunks
    out[det] = {"label": label, "flybys_total": flybys_total, "flybys_hit": flybys_hit,
                "recall_pct": round(100 * flybys_hit / flybys_total, 1) if flybys_total else 0,
                "fired_chunks": tot_fired, "fp_chunks": fp,
                "fp_rate_pct": round(100 * fp / out_chunks, 2) if out_chunks else 0,
                "per_sensor": per_sensor}
    s = out[det]
    print(f"{label:34} recall {s['flybys_hit']}/{s['flybys_total']} ({s['recall_pct']}%)  "
          f"FP {s['fp_chunks']} chunks ({s['fp_rate_pct']}% of non-flyby)")
json.dump(out, open(os.path.join(HERE, "detector_comparison.json"), "w"), indent=2)
