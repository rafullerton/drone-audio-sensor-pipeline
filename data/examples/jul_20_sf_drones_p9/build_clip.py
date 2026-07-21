#!/usr/bin/env python3
"""Rebuild the PATRICK-009 2026-07-20T16:45-18:00Z clip from the Azure archive.

Downloads hours 16+17 (FLAC + manifest) from droneaudioarchmchmr/audio, cuts at
exactly 16:45:00Z using the manifest's cumulative-sample map (bursts overlap/gap
by fractions of a second, so an hour FLAC is not a flat 3600 s), appends hour 17
whole, and writes an 8 kHz mono s16 WAV in standard GANON filename form so
summary detections carry real UTC times. Needs `az` (logged in) + `ffmpeg`.
"""
from __future__ import annotations
import bisect, json, os, subprocess, datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(HERE, "_raw")
ACCOUNT, CONTAINER, DEVICE = "droneaudioarchmchmr", "audio", "PATRICK-009"
DAY, HOURS = "2026/07/20", (16, 17)
CUT = dt.datetime(2026, 7, 20, 16, 45, tzinfo=dt.timezone.utc)


def run(cmd):
    subprocess.run(cmd, check=True)


def fetch():
    os.makedirs(RAW, exist_ok=True)
    for h in HOURS:
        for blob, out in (
            (f"prod/{DEVICE}/{DAY}/{h}.flac", f"{RAW}/{DEVICE}_{h}.flac"),
            (f"manifests/prod/{DEVICE}/{DAY}/{h}.manifest.json", f"{RAW}/{DEVICE}_{h}.json"),
        ):
            if not os.path.exists(out):
                run(["az", "storage", "blob", "download", "--account-name", ACCOUNT,
                     "-c", CONTAINER, "--auth-mode", "key", "-n", blob, "-f", out,
                     "--no-progress", "-o", "none"])


def load(h):
    m = json.load(open(f"{RAW}/{DEVICE}_{h}.json"))
    sr = int(m.get("sample_rate") or 16000)
    bursts = sorted(m["bursts"], key=lambda x: (x["captured_ms"], x["seq"]))
    cms = [b["captured_ms"] for b in bursts]
    cum = [0]
    for b in bursts:
        cum.append(cum[-1] + b["samples"])
    return {"cms": cms, "cum": cum, "sr": sr, "first": m["first_captured_ms"]}


def offset_s(man, t_ms):
    i = bisect.bisect_right(man["cms"], t_ms) - 1
    if i < 0:
        return 0.0
    return man["cum"][i] / man["sr"] + max(0.0, (t_ms - man["cms"][i]) / 1000.0)


def main():
    fetch()
    m16 = load(HOURS[0])
    t_ms = int(CUT.timestamp() * 1000)
    ss = offset_s(m16, t_ms) if t_ms > m16["first"] else 0.0
    start = max(CUT, dt.datetime.fromtimestamp(m16["first"] / 1000, dt.timezone.utc))
    name = os.path.join(HERE, f"PK.{DEVICE}.ext.{start:%Y%m%d_%H%M%S}.wav")
    segs = []
    for i, h in enumerate(HOURS):
        seg = f"{RAW}/_seg{h}.wav"
        cmd = ["ffmpeg", "-y", "-v", "error"]
        if i == 0 and ss > 0:
            cmd += ["-ss", f"{ss:.3f}"]
        cmd += ["-i", f"{RAW}/{DEVICE}_{h}.flac", "-ac", "1", "-ar", "8000",
                "-c:a", "pcm_s16le", seg]
        run(cmd)
        segs.append(seg)
    listf = f"{RAW}/_list.txt"
    with open(listf, "w") as fh:
        for s in segs:
            fh.write(f"file '{s}'\n")
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
         "-i", listf, "-c", "copy", name])
    for s in segs + [listf]:
        os.remove(s)
    print("wrote", name)


if __name__ == "__main__":
    main()
