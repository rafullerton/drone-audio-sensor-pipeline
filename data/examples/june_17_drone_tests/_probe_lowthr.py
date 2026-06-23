import sys, subprocess, numpy as np
PKG="validator/ganon_v4_pkg"; DS="data/examples/june_17_drone_tests"
sys.path.insert(0,PKG)
raw=subprocess.run(["ffmpeg","-v","error","-ss","868","-t","180","-i",f"{DS}/_raw/ARGOS-SHAW-SH096_17.flac","-f","s16le","-ac","1","-ar","8000","-"],capture_output=True).stdout
pcm=np.frombuffer(raw,np.int16)
from ganon_cli_v4 import GanonDetector
det=GanonDetector(config=f"{PKG}/ganon_config_8.2s.json", detection_config=f"{DS}/_lowthr.json",
    template_bank=f"{PKG}/templates_shaw_drones_2temps.npz", module_root=PKG)
def main():
    r=det.detect(pcm,8000)
    print(f"LOWTHR 17:16Z: fired={r['fired']} n_cand={r['n_candidates']} corr_max={r['correlation']:.4f}")
    for c in sorted(r.get('candidates') or [], key=lambda c:-c.correlation)[:8]:
        print(f"   off={c.start_seconds:.0f}s corr={c.correlation:.4f} s1={c.prob_tp_stage1} s2={c.prob_tp_stage2}")
if __name__=="__main__": main()
