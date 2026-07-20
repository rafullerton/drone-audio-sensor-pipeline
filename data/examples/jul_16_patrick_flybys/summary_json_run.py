#!/usr/bin/env python3
"""GANON-only run over PATRICK-007, 2026-07-16 17:00-20:30Z, emitting native
GANON `summary_detection` JSONs (the QST-pipeline format) for EVERY hit.

Config: cascade_stage1_0.0.json -> tp_model_stage1_threshold=0.0,
tp_model_stage2_threshold=0.0, high/low correlation threshold=0.3,
stop_after_first_summary_json=false. No Angels Envy, no suppression: this is
GANON alone, every template candidate that clears corr>=0.3 becomes a detection.

Each hour FLAC is contiguous (720 x 5s bursts = full hour, sub-second gaps), so
a whole-hour 8 kHz WAV named with the true hour-start gives GANON accurate
wall-clock StartTime/EndTime. GANON's own CLI (`--wav ... --output-dir`) writes
the summary JSONs; we then add the 3 QST-pipeline fields (QstChunkIndex /
QstChunkStartUtc / QstChunkEndUtc) that the offline WAV path doesn't populate,
anchoring the 8 s QST chunk grid at 17:00:00Z (verified: idx 659 == 18:27:52Z),
and rename to the production `qstpipe_<idx>_PATRICK007_audio_UNK_<ts>Z_...` form.

  summary_json_run.py <out_dir>     # default: ./summary_detections_ganon_s0
"""
import datetime as dt
import glob
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(HERE, "_raw")
MANI = os.path.join(RAW, "manifests")
PKG = os.path.abspath(os.path.join(HERE, "..", "..", "..", "validator", "ganon_v4_pkg"))
DEV = "PATRICK-007"
HOURS = [17, 18, 19, 20]
DETCFG = os.path.join(HERE, "cascade_stage1_0.0.json")   # s1=0, s2=0, corr=0.3, stop_after_first=false
WINDOW_START = dt.datetime(2026, 7, 16, 17, 0, 0, tzinfo=dt.timezone.utc)
CHUNK_S = 8.0
PY = sys.executable


def hour_start(h):
    m = json.load(open(os.path.join(MANI, f"{DEV}_{h}.json")))
    b = sorted(m["bursts"], key=lambda x: (x["captured_ms"], x["seq"]))
    return dt.datetime.fromtimestamp(b[0]["captured_ms"] / 1000, dt.timezone.utc)


def qst_utc_z(t):
    # match GANON format_qst_utc_z: ...Z with microseconds trimmed when .000000
    s = t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
    s = s.rstrip("0").rstrip(".")
    return s + "Z"


def run_hour(h, wav_dir, raw_out):
    t0 = hour_start(h)
    wav = os.path.join(wav_dir, f"UNK.{DEV}.audio.{t0.strftime('%Y%m%d_%H%M%S')}.wav")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", os.path.join(RAW, f"{DEV}_{h}.flac"),
                    "-ac", "1", "-ar", "8000", wav], check=True)
    out = os.path.join(raw_out, f"hour{h}")
    os.makedirs(out, exist_ok=True)
    subprocess.run([PY, os.path.join(PKG, "ganon_cli_v4.py"), "--wav", wav,
                    "--template-bank", os.path.join(PKG, "templates_shaw_drones_2temps.npz"),
                    "--detection-config", DETCFG,
                    "--config", os.path.join(PKG, "ganon_config_8.2s.json"),
                    "--module-root", PKG, "--output-dir", out],
                   check=True, stdout=subprocess.DEVNULL)
    return sorted(glob.glob(os.path.join(out, "*.json")))


def main():
    out_dir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "summary_detections_ganon_s0")
    os.makedirs(out_dir, exist_ok=True)
    wav_dir = os.path.join(out_dir, "_wav"); os.makedirs(wav_dir, exist_ok=True)
    raw_out = os.path.join(out_dir, "_ganon_raw"); os.makedirs(raw_out, exist_ok=True)

    recs = []   # (start_dt, payload)
    for h in HOURS:
        files = run_hour(h, wav_dir, raw_out)
        for f in files:
            d = json.load(open(f))
            st = dt.datetime.fromisoformat(d["StartTime"])
            recs.append((st, d))
        print(f"hour {h}: {len(files)} detections", flush=True)

    recs.sort(key=lambda r: r[0])
    # QST 8s chunk grid anchored at WINDOW_START; per-chunk within-index
    within = {}
    n = 0
    for st, d in recs:
        idx = int((st - WINDOW_START).total_seconds() // CHUNK_S)
        cstart = WINDOW_START + dt.timedelta(seconds=idx * CHUNK_S)
        cend = cstart + dt.timedelta(seconds=CHUNK_S)
        d["QstChunkIndex"] = idx
        d["QstChunkStartUtc"] = qst_utc_z(cstart)
        d["QstChunkEndUtc"] = qst_utc_z(cend)
        within[idx] = within.get(idx, 0) + 1
        stamp = cstart.strftime("%Y%m%d_%H%M%S")
        name = f"qstpipe_{idx:06d}_{DEV.replace('-', '')}_audio_UNK_{stamp}Z_summary_detection_{within[idx]:06d}.json"
        json.dump(d, open(os.path.join(out_dir, name), "w"), indent=2)
        n += 1
    drones = sum(1 for _, d in recs if d.get("Platform") == "drone")
    print(f"\nwrote {n} summary_detection JSONs to {out_dir}")
    print(f"  Platform=drone: {drones} | Platform=car/other: {n - drones}")
    print(f"  window {qst_utc_z(WINDOW_START)} .. data ends {qst_utc_z(recs[-1][0])}")


if __name__ == "__main__":
    main()
