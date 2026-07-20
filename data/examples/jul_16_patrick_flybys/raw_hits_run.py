#!/usr/bin/env python3
"""EVERY raw GANON hit for PATRICK-007, 2026-07-16 17:00-20:17Z — no gate, no
suppression, no per-chunk summarization. One CSV row per raw template-correlation
detection (connected region >= corr 0.3), including the 100-250 hits that fall
inside a single 8 s window.

This is the layer *below* the summary_detection JSON: a summary aggregates all of
these raw Detections in a chunk into one event (min/max time+freq). Here we keep
every one. It is pre-TP-model, so it is noise-dominated — the point is to show how
much template-correlation signal exists per 8 s window before GANON's gate.

Method: the window is walked as 8 s QST-grid chunks anchored at 17:00:00Z (the
same grid as the summary_detection run). Each chunk's 8.2 s of audio is fed to
GANON with template_chunking DISABLED so run_full_mode runs in-process (identical
27.5 s STFT pad / whitening as production's chunked path for a single chunk); we
wrap GANON's own filter_detections_for_chunk to capture the raw Detection list
plus the time/freq axes, then map each detection's bbox to absolute UTC + Hz.

  raw_hits_run.py [out.csv]     # default: ./_p7_raw_hits.csv (git-ignored)
"""
import csv, json, os, subprocess, sys, datetime as dt
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "..", "..", "validator", "ganon_v4_pkg"))
sys.path.insert(0, PKG)
import ganon_cli_v4 as G
from ganon_cli_v4 import GanonDetector

DEV = "PATRICK-007"
HOURS = [17, 18, 19, 20]
WIN = dt.datetime(2026, 7, 16, 17, 0, 0, tzinfo=dt.timezone.utc)
CHUNK_S = 8
FLYBYS = [("18:25:18", "18:29:42"), ("18:29:46", "18:32:10"), ("19:00:46", "19:15:49"),
          ("19:47:15", "19:54:52"), ("19:54:53", "19:56:22"), ("19:57:01", "19:58:06")]

# ---- capture every raw Detection GANON's own pipeline produces per chunk ----
CAP = {"dets": None, "times": None, "freqs": None}
_orig = G.filter_detections_for_chunk
def _wrap(detections, times, freqs, *a, **k):
    CAP["dets"] = list(detections); CAP["times"] = times; CAP["freqs"] = freqs
    return _orig(detections, times, freqs, *a, **k)
G.filter_detections_for_chunk = _wrap


def in_flyby(t):
    hms = t.strftime("%H:%M:%S")
    return int(any(a <= hms <= b for a, b in FLYBYS))


def hour_start(h):
    m = json.load(open(os.path.join(HERE, "_raw", "manifests", f"{DEV}_{h}.json")))
    b = sorted(m["bursts"], key=lambda x: (x["captured_ms"], x["seq"]))
    return b[0]["captured_ms"]


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "_p7_raw_hits.csv")
    det = GanonDetector(config=os.path.join(HERE, "ganon_config_8.2s_nochunk.json"),
                        detection_config=os.path.join(HERE, "cascade_stage1_0.0.json"),
                        template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)
    firsts = {h: hour_start(h) for h in HOURS}
    flacs = {h: os.path.join(HERE, "_raw", f"{DEV}_{h}.flac") for h in HOURS}
    # last grid chunk = end of hour-20 data
    end = firsts[20] / 1000 + 1030
    last_chunk = int((end - WIN.timestamp()) // CHUNK_S)

    n_rows = 0; fired = 0; total_chunks = 0
    with open(out, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["datetime_utc", "end_utc", "freq_lo_hz", "freq_hi_hz",
                    "correlation", "template", "qst_chunk_idx", "in_flyby"])
        for c in range(0, last_chunk + 1):
            gstart = WIN + dt.timedelta(seconds=c * CHUNK_S)
            h = gstart.hour
            if h not in firsts:
                continue
            off = (gstart.timestamp() * 1000 - firsts[h]) / 1000.0
            if off < 0:
                continue
            raw = subprocess.run(
                ["ffmpeg", "-v", "error", "-ss", f"{off:.3f}", "-t", "8.2",
                 "-i", flacs[h], "-f", "s16le", "-ac", "1", "-ar", "8000", "-"],
                capture_output=True).stdout
            pcm = np.frombuffer(raw, np.int16)
            if pcm.size < 8000 * 8:
                continue
            total_chunks += 1
            CAP["dets"] = None
            det.detect(pcm, 8000)
            dets = CAP["dets"] or []; times = CAP["times"]; freqs = CAP["freqs"]
            if dets:
                fired += 1
            for d in dets:
                t0 = gstart + dt.timedelta(seconds=float(times[d.bbox_cols[0]]))
                t1 = gstart + dt.timedelta(seconds=float(times[d.bbox_cols[1]]))
                f_lo = round(float(freqs[min(d.bbox_rows)]))
                f_hi = round(float(freqs[max(d.bbox_rows)]))
                w.writerow([t0.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                            t1.strftime("%H:%M:%S.%f")[:-3],
                            f_lo, f_hi, round(float(d.peak_value), 4),
                            d.template_name, c, in_flyby(gstart)])
                n_rows += 1
            if c % 100 == 0:
                print(f"  chunk {c}/{last_chunk} ({gstart.strftime('%H:%M')}Z): {n_rows} raw hits so far", flush=True)
    print(f"\nwrote {out}")
    print(f"  {n_rows} raw detections across {fired}/{total_chunks} 8s chunks that fired")
    print(f"  = every hit, incl. multiple per 8s window (no gate, no suppression)")


if __name__ == "__main__":
    main()
