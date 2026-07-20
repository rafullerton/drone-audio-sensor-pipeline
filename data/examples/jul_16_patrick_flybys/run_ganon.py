#!/usr/bin/env python3
"""Run the DEPLOYED GANON cascade over the PATRICK flyby dataset.

"Same GANON we have deployed" = the staged ganon_v4_pkg + the detection config
the live drone-audio-validator loads (VALIDATOR_GANON_V4_DET_CONFIG =
cascade_shaw_drone_8.2WAV_s1_0.5.json: stage1_threshold=0.5, stage2=0.0,
correlation high/low=0.3) + templates_shaw_drones_2temps.npz, at 8 kHz.

For each device clip, each ground-truth flyby window is extracted, downsampled
16 kHz -> 8 kHz (exactly how prod feeds the cascade), and run through
GanonDetector.detect(). Prints fired / n_candidates / peak correlation per
flyby and a recall summary.

Usage:
  run_ganon.py                # all devices, all flybys
  run_ganon.py PATRICK-006    # one device
  run_ganon.py --json out.json   # also write structured results
"""
from __future__ import annotations
import json, os, subprocess, sys
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
PKG = os.path.join(REPO, "validator", "ganon_v4_pkg")
sys.path.insert(0, PKG)
SR = 8000

# The live validator's config (drone-audio-validator env). Swap here only to
# A/B a different cascade — the default IS what production runs.
DETECTION_CONFIG = os.path.join(PKG, "cascade_shaw_drone_8.2WAV_s1_0.5.json")
GANON_CONFIG = os.path.join(PKG, "ganon_config_8.2s.json")
TEMPLATE_BANK = os.path.join(PKG, "templates_shaw_drones_2temps.npz")
PAD_WINDOW_S = 5.0  # a little context each side of the annotated flyby window


def extract(flac: str, off0: float, off1: float) -> np.ndarray:
    a = max(0.0, off0 - PAD_WINDOW_S)
    dur = (off1 + PAD_WINDOW_S) - a
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{dur:.3f}",
         "-i", flac, "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
        capture_output=True).stdout
    return np.frombuffer(raw, np.int16)


def main():
    json_out = None
    detection_config = DETECTION_CONFIG
    argv = sys.argv[1:]
    if "--json" in argv:
        i = argv.index("--json")
        json_out = argv[i + 1]
        del argv[i:i + 2]                 # drop the flag AND its value
    if "--config" in argv:
        i = argv.index("--config")
        detection_config = os.path.abspath(argv[i + 1])
        del argv[i:i + 2]
    positional = [a for a in argv if not a.startswith("--")]
    only = positional[0] if positional else None

    gt = json.load(open(os.path.join(HERE, "ground_truth.json")))
    from ganon_cli_v4 import GanonDetector
    det = GanonDetector(config=GANON_CONFIG, detection_config=detection_config,
                        template_bank=TEMPLATE_BANK, module_root=PKG)
    print(f"GANON cascade: {os.path.basename(detection_config)} @ {SR} Hz "
          f"(deployed = Phantom / drone-audio-validator)\n")

    results, hit, total = [], 0, 0
    for device, d in gt["devices"].items():
        if only and device != only:
            continue
        flac = os.path.join(HERE, d["file"])
        if not os.path.exists(flac):
            print(f"{device}: {d['file']} missing — run build_dataset.py"); continue
        print(f"== {device}  ({d['duration_s']/60:.0f} min, {d['n_flybys_covered']} flybys) ==")
        for f in d["flybys"]:
            pcm = extract(flac, f["off_start_s"], f["off_end_s"])
            rms = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2))) if pcm.size else 0.0
            r = det.detect(pcm, SR)
            total += 1
            fired = bool(r["fired"])
            hit += fired
            corr = r.get("correlation", 0.0)
            print(f"  {f['start']}Z alt={f['max_alt_ft']}ft  fired={fired}  "
                  f"n_cand={r['n_candidates']}  corr_max={corr:.4f}  rms={rms:.0f}")
            results.append({"device": device, "flyby_utc": f["start"],
                            "max_alt_ft": f["max_alt_ft"], "fired": fired,
                            "n_candidates": r["n_candidates"],
                            "correlation": round(corr, 4), "rms": round(rms)})
        print()
    print(f"RECALL: {hit}/{total} flyby windows fired "
          f"({100*hit/total:.0f}%)" if total else "no flybys evaluated")
    if json_out:
        json.dump({"detection_config": os.path.basename(detection_config),
                   "sample_rate": SR, "recall": f"{hit}/{total}",
                   "results": results}, open(json_out, "w"), indent=2)
        print(f"wrote {json_out}")


if __name__ == "__main__":
    main()
