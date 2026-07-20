#!/usr/bin/env python3
"""Render _p7_raw_hits.csv (every raw GANON hit) into GANON's summary_detection
JSON schema — one object per raw hit. The raw layer only carries geometry, so
Platform / ProbTP{,Stage1,Stage2} / Features are null (those are computed only at
the summary layer, over a whole cluster). No GANON rerun; pure CSV -> JSON.

  raw_hits_to_json.py                 # -> _p7_raw_hits.ndjson (+ .json array)
  raw_hits_to_json.py --min-corr 0.5  # only raw hits with correlation >= 0.5
"""
import csv, json, os, sys, datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "_p7_raw_hits.csv")
WIN = dt.datetime(2026, 7, 16, 17, 0, 0, tzinfo=dt.timezone.utc)


def qz(t):
    s = t.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0").rstrip(".")
    return s + "Z"


def main():
    min_corr = 0.0
    if "--min-corr" in sys.argv:
        min_corr = float(sys.argv[sys.argv.index("--min-corr") + 1])
    ndj = os.path.join(HERE, "_p7_raw_hits.ndjson")
    arr = os.path.join(HERE, "_p7_raw_hits.json")
    objs = []
    for r in csv.DictReader(open(SRC)):
        if float(r["correlation"]) < min_corr:
            continue
        st = dt.datetime.fromisoformat(r["datetime_utc"].replace("Z", "+00:00"))
        et = dt.datetime.fromisoformat(f"{st.strftime('%Y-%m-%d')}T{r['end_utc']}+00:00")
        if et < st:
            et += dt.timedelta(days=1)
        ci = int(r["qst_chunk_idx"])
        cs = WIN + dt.timedelta(seconds=ci * 8)
        objs.append({
            "StartTime": st.isoformat(), "EndTime": et.isoformat(),
            "MinFreq": float(r["freq_lo_hz"]), "MaxFreq": float(r["freq_hi_hz"]),
            "Correlation": float(r["correlation"]),
            "Platform": None,                                    # raw layer: unclassified
            "Station": "PATRICK-007", "Network": "UNK", "Channel": "audio",
            "Template": r["template"],
            "ProbTP": None, "ProbTPStage1": None, "ProbTPStage2": None,  # summary-layer only
            "Features": None,                                    # summary-layer only
            "QstChunkIndex": ci,
            "QstChunkStartUtc": qz(cs),
            "QstChunkEndUtc": qz(cs + dt.timedelta(seconds=8)),
            "InFlyby": bool(int(r["in_flyby"])),
        })
    with open(ndj, "w") as f:
        for o in objs:
            f.write(json.dumps(o) + "\n")
    json.dump(objs, open(arr, "w"))
    print(f"wrote {len(objs)} objects (min_corr={min_corr}) -> {ndj} and {arr}")


if __name__ == "__main__":
    main()
