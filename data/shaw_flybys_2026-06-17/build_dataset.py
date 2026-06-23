#!/usr/bin/env python3
"""Build the SH081/096/099 drone-flyby test dataset (2026-06-17).

Source of flyby TIMES: a merged DJI flight-telemetry log (merged_output.xlsx) —
several short flights on 2026-06-17; airborne windows (height_above_takeoff>15ft)
are the flybys. Source of AUDIO: the Azure archive (ARGOS-SHAW-SH0XX hourly FLACs,
8 kHz mono) for the three sensors that recorded the flights.

Per the operator: timing isn't clean (5 s bursts overlap ~0.2 s each so each hour
FLAC runs ~3730 s for 3597 s wall-clock), so we DON'T crop tight — we grab the
entire flyby block + 5 min on each side as one continuous clip per sensor, and
annotate the individual flyby windows in ground_truth.json.

UTC->FLAC-offset is exact: the per-hour manifest lists every burst's captured_ms
and sample count, so offset(T) = (cumulative samples before the burst at T)/8000.
"""
from __future__ import annotations
import bisect, glob, json, os, subprocess, sys
import datetime as dt
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(HERE, "_raw")
MANI = os.path.join(RAW, "manifests")
XLSX = os.path.expanduser("~/Downloads/merged_output.xlsx")
SR = 8000
PAD_S = 300  # 5 min each side
SENSORS = {  # sensor -> hours present in the archive for 2026-06-17
    "ARGOS-SHAW-SH096": [15, 16, 17, 18],
    "ARGOS-SHAW-SH081": [17, 18],
    "ARGOS-SHAW-SH099": [17, 18],
}
DAY = dt.datetime(2026, 6, 17, tzinfo=dt.timezone.utc)


def u(ms: float) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%H:%M:%S")


def flyby_windows() -> list[dict]:
    df = pd.read_excel(XLSX)
    df["dt"] = pd.to_datetime(df["datetime(utc)"], errors="coerce", utc=True)
    df = df.dropna(subset=["dt"]).sort_values("dt").reset_index(drop=True)
    alt = pd.to_numeric(df["height_above_takeoff(feet)"], errors="coerce").fillna(0)
    df["air"] = alt > 15
    gap = df["dt"].diff().dt.total_seconds() > 90
    seg = ((df["air"] != df["air"].shift()) | gap).cumsum()
    out = []
    for _, g in df[df["air"]].groupby(seg[df["air"]]):
        a, b = g["dt"].min(), g["dt"].max()
        if (b - a).total_seconds() < 10:
            continue
        am = float(pd.to_numeric(g["height_above_takeoff(feet)"], errors="coerce").max())
        out.append({"start_ms": int(a.timestamp() * 1000),
                    "end_ms": int(b.timestamp() * 1000),
                    "max_alt_ft": round(am)})
    return out


def load_manifest(sensor: str, hour: int):
    p = os.path.join(MANI, f"{sensor}_{hour}.json")
    m = json.load(open(p))
    bursts = sorted(m["bursts"], key=lambda x: (x["captured_ms"], x["seq"]))
    cms = [b["captured_ms"] for b in bursts]
    cum = [0]
    for b in bursts:
        cum.append(cum[-1] + b["samples"])
    return {"cms": cms, "cum": cum, "total_s": cum[-1] / SR,
            "first": m["first_captured_ms"], "last": m["last_captured_ms"]}


def offset_s(man, t_ms: int) -> float:
    """Exact FLAC offset (s) for wall-clock t_ms within this hour's FLAC."""
    i = bisect.bisect_right(man["cms"], t_ms) - 1
    if i < 0:
        return 0.0
    return man["cum"][i] / SR + max(0.0, (t_ms - man["cms"][i]) / 1000.0)


def run(cmd):
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    fb = flyby_windows()
    block_start = min(f["start_ms"] for f in fb) - PAD_S * 1000
    block_end = max(f["end_ms"] for f in fb) + PAD_S * 1000
    print(f"flyby block (+5min): {u(block_start)} -> {u(block_end)}Z  ({len(fb)} flybys)")

    gt = {
        "dataset": "shaw_flybys_2026-06-17",
        "date_utc": "2026-06-17",
        "sample_rate": SR,
        "flyby_source": "merged_output.xlsx (DJI flight telemetry; airborne >15ft AGL)",
        "audio_source": "Azure archive prod/ARGOS-SHAW-SH0XX/2026/06/17/*.flac (8kHz mono)",
        "block_utc": [u(block_start), u(block_end)],
        "pad_seconds": PAD_S,
        "sensors": {},
        "flybys_utc": [{"start": u(f["start_ms"]), "end": u(f["end_ms"]),
                        "dur_s": round((f["end_ms"] - f["start_ms"]) / 1000),
                        "max_alt_ft": f["max_alt_ft"]} for f in fb],
    }

    for sensor, hours in SENSORS.items():
        mans = {h: load_manifest(sensor, h) for h in hours}
        # clip starts at max(block_start, sensor's first audio); ends at block_end.
        s_first = mans[hours[0]]["first"]
        clip_start = max(block_start, s_first)
        # Build ordered segments (file, ss, dur) covering [clip_start, block_end].
        segs, seg_starts_out, cur_out = [], {}, 0.0
        for h in hours:
            man = mans[h]
            flac = os.path.join(RAW, f"{sensor}_{h}.flac")
            ss = offset_s(man, clip_start) if h == hours[0] and clip_start > man["first"] else 0.0
            dur = man["total_s"] - ss
            segs.append((flac, ss, dur))
            seg_starts_out[h] = (cur_out, ss)  # (output offset of this seg, flac ss)
            cur_out += dur
        # Extract + concat via ffmpeg, encode final FLAC (compact, lossless, 8k mono).
        slug = sensor.lower()
        tmps = []
        for i, (flac, ss, dur) in enumerate(segs):
            t = os.path.join(RAW, f"_seg_{slug}_{i}.wav")
            cmd = ["ffmpeg", "-y", "-v", "error"]
            if ss > 0:
                cmd += ["-ss", f"{ss:.3f}"]
            cmd += ["-i", flac, "-ar", str(SR), "-ac", "1", "-c:a", "pcm_s16le", t]
            run(cmd)
            tmps.append(t)
        listf = os.path.join(RAW, f"_list_{slug}.txt")
        with open(listf, "w") as fh:
            for t in tmps:
                fh.write(f"file '{t}'\n")
        out = os.path.join(HERE, f"{slug}.flac")
        run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listf,
             "-ar", str(SR), "-ac", "1", "-c:a", "flac", out])
        for t in tmps:
            os.remove(t)
        os.remove(listf)
        dur_total = cur_out
        # Per-flyby offset in THIS sensor's output clip (only flybys it covers).
        covered = []
        for f in fb:
            h = dt.datetime.fromtimestamp(f["start_ms"] / 1000, dt.timezone.utc).hour
            if h not in mans:
                continue
            man = mans[h]
            base_out, seg_ss = seg_starts_out[h]
            o0 = base_out + (offset_s(man, f["start_ms"]) - seg_ss)
            o1 = base_out + (offset_s(man, f["end_ms"]) - seg_ss)
            covered.append({"start": u(f["start_ms"]), "off_start_s": round(o0, 1),
                            "off_end_s": round(o1, 1), "max_alt_ft": f["max_alt_ft"]})
        gt["sensors"][sensor] = {
            "file": f"{slug}.flac",
            "clip_start_utc": u(clip_start),
            "duration_s": round(dur_total, 1),
            "hours_present": hours,
            "n_flybys_covered": len(covered),
            "flybys": covered,
        }
        print(f"  {sensor}: {slug}.flac  start={u(clip_start)}Z  dur={dur_total/60:.1f}min  "
              f"flybys_covered={len(covered)}/{len(fb)}")

    with open(os.path.join(HERE, "ground_truth.json"), "w") as fh:
        json.dump(gt, fh, indent=2)
    print("wrote ground_truth.json")


if __name__ == "__main__":
    main()
