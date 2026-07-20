#!/usr/bin/env python3
"""Score GANON on EVERY 5s burst of PATRICK-007's flyby windows once (no gate,
no suppression); cache per burst. All under __main__ so GANON's multiprocessing
chunk workers don't re-execute this module on spawn."""
import json, os, subprocess, sys
import numpy as np
HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.abspath(os.path.join(HERE, "..", "..", "..", "validator", "ganon_v4_pkg"))
sys.path.insert(0, PKG)
CLIP = os.path.join(HERE, "patrick-007.flac")
SR8 = 8000; BURST = 5.0; WIN = 10.0

def main():
    import sys
    cfg = sys.argv[1] if len(sys.argv)>1 else f"{PKG}/cascade_shaw_drone_8.2WAV_s1_0.5.json"
    outp = sys.argv[2] if len(sys.argv)>2 else f"{HERE}/_p7_per_burst.json"
    ae = json.load(open(f"{HERE}/_p7_ae_sweep.json"))
    gt = json.load(open(f"{HERE}/ground_truth.json"))["devices"]["PATRICK-007"]
    off = {f["start"]: f for f in gt["flybys"]}
    from ganon_cli_v4 import GanonDetector
    det = GanonDetector(config=f"{PKG}/ganon_config_8.2s.json",
        detection_config=cfg,
        template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)
    out = []
    for w in ae["per_flyby"]:
        base = off[w["flyby"]]["off_start_s"]; bursts = []
        for i, s in enumerate(w["scores"]):
            raw = subprocess.run(
                ["ffmpeg","-v","error","-ss",f"{max(0,base+i*BURST-BURST):.3f}",
                 "-t",f"{WIN:.3f}","-i",CLIP,"-f","s16le","-ac","1","-ar",str(SR8),"-"],
                capture_output=True).stdout
            r = det.detect(np.frombuffer(raw, np.int16), SR8)
            bursts.append({"i":i,"ae":s,"fired":bool(r["fired"]),"corr":round(r.get("correlation",0),3)})
        out.append({"flyby":w["flyby"],"alt":off[w["flyby"]]["max_alt_ft"],"bursts":bursts})
        print(f"scored {w['flyby']}: {len(bursts)} bursts, {sum(b['fired'] for b in bursts)} GANON-fired", flush=True)
    json.dump(out, open(outp,"w"), indent=1)
    print("wrote", outp)

if __name__ == "__main__":
    main()
