"""Build a multi-hour EMPTY-Shaw replay clip with a known real Shaw drone spliced
in every 15 minutes — for injection into one BLANTONS simulated sensor.

  - Background bed : real empty/negative Shaw windows (flyover-data/clips_neg),
                     single station, concatenated + looped to the full duration.
  - Drone events   : real Shaw flyby audio (flyover-data/clips), one DISTINCT
                     ~60 s flyby centered in each 15-minute slot, overwriting the
                     bed (the window holds the exact audio detectors fired on).

Output mirrors the existing simulator/data/sim_clips schema: an 8 kHz mono PCM16 .wav plus a
`<name>.ground_truth.json` (replay_fleet `flybys` + a full `events` list). The .wav
is gitignored (large); the ground truth + README are committed.
"""
import datetime as dt
import glob
import json
import os
import re
from collections import defaultdict

import numpy as np
import soundfile as sf

SR = 8000
HOURS = 4
TOTAL_S = HOURS * 3600          # 14400
SLOT_S = 900                    # drone every 15 min
DRONE_S = 60                    # ~60 s realistic flyby
N_EVENTS = TOTAL_S // SLOT_S    # 16
DRONE_N = DRONE_S * SR
BED_STATION = "SH002"           # most empty windows (~2.9 h), loops to fill 4 h

NEG = "/Users/josephwehlen/dev/flyover-data/clips_neg"
POS = "/Users/josephwehlen/dev/flyover-data/clips"
# Committed top-level data/ (simulator/data is gitignored); GT+README tracked, wav ignored.
OUT_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "data", "sim_shaw_empty_4h")
NAME = "shaw_empty_4h_drone15_8k"

_RE = re.compile(r"SH\.(SH\d+)\.Scell\.(\d{8})_(\d{6})")

def _parse(p):
    m = _RE.match(os.path.basename(p))
    if not m:
        return None
    st, d, t = m.groups()
    return st, dt.datetime.strptime(d + t, "%Y%m%d%H%M%S")

def _wav(d):  # window dir -> its .wav
    w = glob.glob(os.path.join(d, "*.wav"))
    return w[0] if w else None

def _read(path):
    x, sr = sf.read(path, dtype="int16")
    assert sr == SR, f"{path} is {sr}Hz, expected {SR}"
    return x if x.ndim == 1 else x.mean(1).astype(np.int16)

def build_bed():
    """Single-station empty bed, real windows in time order, looped to TOTAL_S."""
    wins = sorted((_parse(p)[1], _wav(p)) for p in glob.glob(f"{NEG}/*")
                  if _parse(p) and _parse(p)[0] == BED_STATION and _wav(p))
    segs = [_read(w) for _, w in wins]
    bed = np.zeros(TOTAL_S * SR, dtype=np.int16)
    pos, i = 0, 0
    while pos < bed.size:
        s = segs[i % len(segs)]
        take = min(s.size, bed.size - pos)
        bed[pos:pos + take] = s[:take]
        pos += take
        i += 1
    return bed, len({w for _, w in wins})

def flyby_runs():
    """Contiguous (<=8 s gap) same-station runs of drone windows, longest first."""
    bystat = defaultdict(list)
    for p in glob.glob(f"{POS}/*"):
        r = _parse(p)
        if r and _wav(p):
            bystat[r[0]].append((r[1], _wav(p)))
    runs = []
    for st, items in bystat.items():
        items.sort()
        cur = [items[0]]
        for prev, nxt in zip(items, items[1:]):
            if (nxt[0] - prev[0]).total_seconds() <= 8:
                cur.append(nxt)
            else:
                runs.append((st, cur)); cur = [nxt]
        runs.append((st, cur))
    return sorted([(st, r) for st, r in runs if len(r) >= 15], key=lambda x: -len(x[1]))

def pick_events(runs):
    """16 distinct runs, round-robin across stations for variety."""
    by = defaultdict(list)
    for st, r in runs:
        by[st].append(r)
    order = sorted(by, key=lambda s: -len(by[s]))
    picked = []
    while len(picked) < N_EVENTS:
        for st in order:
            if by[st]:
                picked.append((st, by[st].pop(0)))
                if len(picked) == N_EVENTS:
                    break
    return picked

def drone_audio(run):
    """First DRONE_N samples of a flyby (concatenate its windows, trim/pad)."""
    buf = np.concatenate([_read(w) for _, w in run])
    if buf.size >= DRONE_N:
        return buf[:DRONE_N]
    out = np.zeros(DRONE_N, dtype=np.int16)   # short run: loop to fill 60 s
    pos = 0
    while pos < DRONE_N:
        take = min(buf.size, DRONE_N - pos)
        out[pos:pos + take] = buf[:take]; pos += take
    return out

def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    bed, n_bed_unique = build_bed()
    events = pick_events(flyby_runs())

    flybys, ev_meta = [], []
    for i, (st, run) in enumerate(events):
        start_s = i * SLOT_S + (SLOT_S - DRONE_S) // 2     # centered in the slot
        s0 = start_s * SR
        bed[s0:s0 + DRONE_N] = drone_audio(run)            # overwrite empty -> drone
        flybys.append({"start_s": float(start_s), "end_s": float(start_s + DRONE_S),
                       "cpa_s": float(start_s + DRONE_S / 2)})
        ev_meta.append({"kind": "real_drone", "sensor": st,
                        "source_ts": run[0][0].strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "start_s": float(start_s), "end_s": float(start_s + DRONE_S),
                        "n_src_windows": len(run[:15]),
                        "src_windows": [os.path.basename(w) for _, w in run[:15]]})

    wav_path = os.path.join(OUT_DIR, f"{NAME}.wav")
    sf.write(wav_path, bed, SR, subtype="PCM_16")
    gt = {"sample_rate_hz": SR, "total_seconds": TOTAL_S, "frame_seconds": 1,
          "background": {"source": "real empty/negative Shaw windows (flyover-data/clips_neg)",
                         "station": BED_STATION, "n_unique_windows": n_bed_unique,
                         "note": "real empty-Shaw 4 s windows in time order, looped to fill; treat as negative (not hand-verified)"},
          "splice": {"slot_seconds": SLOT_S, "drone_seconds": DRONE_S,
                     "placement": "one distinct real flyby centered in each 15-min slot, overwriting the bed"},
          "flybys": flybys, "n_real_drones": len(flybys), "n_false_positives": 0,
          "events": ev_meta}
    with open(os.path.join(OUT_DIR, f"{NAME}.ground_truth.json"), "w") as f:
        json.dump(gt, f, indent=2)

    dur = bed.size / SR
    print(f"wrote {wav_path}  {dur/3600:.2f}h {bed.size} samp  bed_station={BED_STATION}({n_bed_unique} uniq win)")
    print(f"events: {len(flybys)} drones @ {[int(e['start_s']) for e in flybys]}")
    print(f"stations used: {sorted({e['sensor'] for e in ev_meta})}")

if __name__ == "__main__":
    main()
