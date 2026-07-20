#!/usr/bin/env python3
"""Build the PATRICK-006..010 drone-flyby test dataset (2026-07-16).

Source of flyby TIMES: ~/Downloads/Jul-16th-merged-output.csv — a DJI flight
telemetry log (three short flights on 2026-07-16); airborne windows
(height_above_takeoff > 15 ft) are the flybys → 3 windows.

Source of AUDIO: the Azure archive (prod/PATRICK-00X/2026/07/16/HH.flac, and the
sibling manifests/ prefix), 16 kHz mono — Patrick is a phone (quad-ring) fleet.

Per the June-17 operator note, burst timing isn't clean (5 s bursts overlap/gap
by fractions of a second, so an hour FLAC isn't a flat 3600 s), so we DON'T crop
tight — one continuous clip per phone spanning the whole flyby block + 5 min on
each side, with the individual flyby windows annotated in ground_truth.json.

Clips are kept at NATIVE 16 kHz (faithful to the phone recording). run_ganon.py
downsamples each window to 8 kHz at run time — exactly how production feeds the
deployed GANON cascade (its config is 8 kHz).

UTC->FLAC-offset is exact: each hour manifest lists every burst's captured_ms +
sample count, so offset(T) = (cumulative samples before the burst at T) / SR_SRC.
"""
from __future__ import annotations
import bisect, csv, json, os, subprocess
import datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(HERE, "_raw")
MANI = os.path.join(RAW, "manifests")
CSV = os.path.expanduser("~/Downloads/Jul-16th-merged-output.csv")
PAD_S = 300  # 5 min each side
DEVICES = ["PATRICK-006", "PATRICK-007", "PATRICK-008", "PATRICK-009", "PATRICK-010"]
HOURS = [18, 19, 20]  # cover the flyby block 18:20 -> 20:03 UTC
DAY = dt.datetime(2026, 7, 16, tzinfo=dt.timezone.utc)


def u(ms: float) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%H:%M:%S")


def _pt(s: str) -> dt.datetime:
    return dt.datetime.strptime(s.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def flyby_windows() -> list[dict]:
    """Airborne segments (height_above_takeoff > 15 ft), split on >90 s gaps."""
    rows = []
    for r in csv.DictReader(open(CSV)):
        if not r.get("datetime(utc)", "").strip():
            continue
        rows.append((_pt(r["datetime(utc)"]), _f(r["height_above_takeoff(feet)"])))
    rows.sort(key=lambda x: x[0])
    out, cur, prev = [], None, None
    for t, alt in rows:
        air = alt > 15
        new_seg = prev is not None and (t - prev).total_seconds() > 90
        if air and (cur is None or new_seg):
            if cur:
                out.append(cur)
            cur = {"a": t, "b": t, "max_alt": alt}
        elif air and cur:
            cur["b"] = t
            cur["max_alt"] = max(cur["max_alt"], alt)
        elif not air and cur:
            out.append(cur)
            cur = None
        prev = t
    if cur:
        out.append(cur)
    return [{"start_ms": int(s["a"].timestamp() * 1000),
             "end_ms": int(s["b"].timestamp() * 1000),
             "max_alt_ft": round(s["max_alt"])}
            for s in out if (s["b"] - s["a"]).total_seconds() >= 10]


def load_manifest(device: str, hour: int):
    m = json.load(open(os.path.join(MANI, f"{device}_{hour}.json")))
    sr = int(m.get("sample_rate") or 16000)
    bursts = sorted(m["bursts"], key=lambda x: (x["captured_ms"], x["seq"]))
    cms = [b["captured_ms"] for b in bursts]
    cum = [0]
    for b in bursts:
        cum.append(cum[-1] + b["samples"])
    return {"cms": cms, "cum": cum, "sr": sr, "total_s": cum[-1] / sr,
            "first": m["first_captured_ms"], "last": m["last_captured_ms"]}


def offset_s(man, t_ms: int) -> float:
    """Exact time offset (s) for wall-clock t_ms within this hour's FLAC."""
    i = bisect.bisect_right(man["cms"], t_ms) - 1
    if i < 0:
        return 0.0
    return man["cum"][i] / man["sr"] + max(0.0, (t_ms - man["cms"][i]) / 1000.0)


def run(cmd):
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def present_hours(device: str) -> list[int]:
    return [h for h in HOURS if os.path.exists(os.path.join(MANI, f"{device}_{h}.json"))]


def main():
    fb = flyby_windows()
    block_start = min(f["start_ms"] for f in fb) - PAD_S * 1000
    block_end = max(f["end_ms"] for f in fb) + PAD_S * 1000
    print(f"flyby block (+5min): {u(block_start)} -> {u(block_end)}Z  ({len(fb)} flybys)")

    gt = {
        "dataset": "jul_16_patrick_flybys",
        "date_utc": "2026-07-16",
        "sample_rate_source": 16000,
        "ganon_sample_rate": 8000,
        "flyby_source": "Jul-16th-merged-output.csv (DJI flight telemetry; airborne >15ft AGL)",
        "audio_source": "Azure archive prod/PATRICK-00X/2026/07/16/*.flac (16kHz mono)",
        "ganon_deployed": {
            "detection_config": "cascade_shaw_drone_8.2WAV_s1_0.5.json",
            "template_bank": "templates_shaw_drones_2temps.npz",
            "validator_name": "Phantom",
            "note": "matches the live drone-audio-validator env (VALIDATOR_GANON_V4_*)",
        },
        "block_utc": [u(block_start), u(block_end)],
        "pad_seconds": PAD_S,
        "devices": {},
        "flybys_utc": [{"start": u(f["start_ms"]), "end": u(f["end_ms"]),
                        "dur_s": round((f["end_ms"] - f["start_ms"]) / 1000),
                        "max_alt_ft": f["max_alt_ft"]} for f in fb],
    }

    for device in DEVICES:
        hours = present_hours(device)
        if not hours:
            print(f"  {device}: no archive hours present — skipped")
            continue
        mans = {h: load_manifest(device, h) for h in hours}
        clip_start = max(block_start, mans[hours[0]]["first"])
        segs, seg_starts_out, cur_out = [], {}, 0.0
        for h in hours:
            man = mans[h]
            flac = os.path.join(RAW, f"{device}_{h}.flac")
            ss = offset_s(man, clip_start) if h == hours[0] and clip_start > man["first"] else 0.0
            dur = man["total_s"] - ss
            segs.append((flac, ss, dur))
            seg_starts_out[h] = (cur_out, ss)
            cur_out += dur
        slug = device.lower()
        tmps = []
        for i, (flac, ss, dur) in enumerate(segs):
            t = os.path.join(RAW, f"_seg_{slug}_{i}.wav")
            cmd = ["ffmpeg", "-y", "-v", "error"]
            if ss > 0:
                cmd += ["-ss", f"{ss:.3f}"]
            cmd += ["-i", flac, "-ac", "1", "-c:a", "pcm_s16le", t]  # keep native 16k
            run(cmd)
            tmps.append(t)
        listf = os.path.join(RAW, f"_list_{slug}.txt")
        with open(listf, "w") as fh:
            for t in tmps:
                fh.write(f"file '{t}'\n")
        out = os.path.join(HERE, f"{slug}.flac")
        run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listf,
             "-ac", "1", "-c:a", "flac", out])
        for t in tmps:
            os.remove(t)
        os.remove(listf)
        covered = []
        for f in fb:
            h = dt.datetime.fromtimestamp(f["start_ms"] / 1000, dt.timezone.utc).hour
            if h not in mans:
                continue
            # A flyby before this device's audio actually starts is NOT covered
            # (e.g. PATRICK-010's hour-18 archive begins ~18:48, after the first
            # two flybys) — don't annotate a bogus 0 s offset for it.
            if f["start_ms"] < clip_start:
                continue
            man = mans[h]
            base_out, seg_ss = seg_starts_out[h]
            o0 = base_out + (offset_s(man, f["start_ms"]) - seg_ss)
            o1 = base_out + (offset_s(man, f["end_ms"]) - seg_ss)
            covered.append({"start": u(f["start_ms"]), "off_start_s": round(o0, 1),
                            "off_end_s": round(o1, 1), "max_alt_ft": f["max_alt_ft"]})
        gt["devices"][device] = {
            "file": f"{slug}.flac",
            "clip_start_utc": u(clip_start),
            "duration_s": round(cur_out, 1),
            "hours_present": hours,
            "n_flybys_covered": len(covered),
            "flybys": covered,
        }
        print(f"  {device}: {slug}.flac  start={u(clip_start)}Z  dur={cur_out/60:.1f}min  "
              f"flybys_covered={len(covered)}/{len(fb)}")

    with open(os.path.join(HERE, "ground_truth.json"), "w") as fh:
        json.dump(gt, fh, indent=2)
    print("wrote ground_truth.json")


if __name__ == "__main__":
    main()
