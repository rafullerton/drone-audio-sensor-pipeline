"""Generate the Shaw-known-positives GANON v6p eval fixture (mirrors the
quiet-room fixture): per-chunk GANON decisions at 5s and 10s windows + summary,
on the 87 real Shaw field positives. Run with the ganon-v4 .venv-cli."""
import glob, hashlib, json, os, sys
import numpy as np, soundfile as sf
from scipy.signal import resample_poly

REPO = "/Users/josephwehlen/dev/drone-audio-sensor-pipeline"
PKG = f"{REPO}/validator/ganon_v4_pkg"
SRC = "/Users/josephwehlen/dev/yamnet-drone-detector/detection-audio"
OUT = f"{REPO}/data/examples/shaw_known_positives_2026-06-19"
os.makedirs(f"{OUT}/audio", exist_ok=True)

sys.path.insert(0, PKG)
from ganon_cli_v4 import GanonDetector
det = GanonDetector(config=f"{PKG}/ganon_config_8.2s.json",
                    detection_config=f"{PKG}/drone_8.2WAV.json",
                    template_bank=f"{PKG}/templates_drones_2temps.npz",
                    module_root=PKG)
try:
    det.detect(np.zeros(8000, dtype=np.int16), 8000)
except Exception:
    pass

SR = 8000
WINDOWS = {"5s": 5, "10s": 10}
clips = sorted(glob.glob(f"{SRC}/**/*.wav", recursive=True))

jl = {w: open(f"{OUT}/ganon-v6p-{w}.jsonl", "w") for w in WINDOWS}
manifest = open(f"{OUT}/manifest.jsonl", "w")
res = {w: {"clips": 0, "confirmed": 0, "chunks": 0, "fired_chunks": 0, "corrs": []} for w in WINDOWS}

for c in clips:
    rel = "/".join(c.split("/")[-2:])               # date/clip.wav
    station = os.path.basename(c).split("_")[0]      # SH003 ...
    x, sr0 = sf.read(c, dtype="float32", always_2d=False)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if sr0 != SR:
        from math import gcd
        g = gcd(int(sr0), SR)
        x = resample_poly(x, SR // g, int(sr0) // g)
    pcm16 = np.clip(x * 32768.0, -32768, 32767).astype(np.int16)
    dur = len(pcm16) / SR
    sha = hashlib.sha256(open(c, "rb").read()).hexdigest()[:16]
    # bundle the 8k mono audio (FLAC, lossless) so the fixture is self-contained
    out_au = f"{OUT}/audio/{station}__{os.path.basename(c).replace('.wav','')}.flac"
    sf.write(out_au, pcm16, SR)

    per = {}
    for w, secs in WINDOWS.items():
        n = secs * SR
        wins = [pcm16[i:i + n] for i in range(0, max(1, len(pcm16)), n) if len(pcm16[i:i + n]) >= n // 2]
        confirmed = False; maxcorr = 0.0
        for ci, seg in enumerate(wins):
            r = det.detect(np.asarray(seg), SR)
            fired = bool(r.get("fired")); corr = float(r.get("correlation") or 0.0)
            prob = r.get("prob_tp"); prob = float(prob) if prob is not None else 0.0
            jl[w].write(json.dumps({"ver": "ganon-v6p", "clip": rel, "station": station,
                "win_s": secs, "chunk": ci, "off_s": ci * secs,
                "fired": fired, "corr": round(corr, 4), "prob_tp": round(prob, 3)}) + "\n")
            res[w]["chunks"] += 1
            if fired:
                res[w]["fired_chunks"] += 1; confirmed = True
            maxcorr = max(maxcorr, corr)
        res[w]["clips"] += 1
        res[w]["confirmed"] += int(confirmed)
        res[w]["corrs"].append(round(maxcorr, 4))
        per[w] = {"confirmed": confirmed, "chunks": len(wins), "max_corr": round(maxcorr, 4)}
    manifest.write(json.dumps({"clip": rel, "station": station, "audio": f"audio/{os.path.basename(out_au)}",
        "sample_rate_hz": SR, "duration_s": round(dur, 1), "src_sha256_16": sha,
        "ganon_v6p": per}) + "\n")
    print(f"  {rel:42} 5s={'Y' if per['5s']['confirmed'] else '.'} 10s={'Y' if per['10s']['confirmed'] else '.'} maxcorr10={per['10s']['max_corr']}")

for f in list(jl.values()) + [manifest]:
    f.close()

summary = {
  "name": "shaw_known_positives_2026-06-19",
  "purpose": "GANON v6p (Phantom) recall fixture on the 87 KNOWN Shaw drone detections (real field positives). Ground truth = drone PRESENT, so every clip SHOULD confirm; non-fires are recall misses. Companion to quiet_room_patrick_2026-06-12 (which measures FALSE positives). Quantifies the cascade's stage-2 recall and the 5s->10s validator-window gain.",
  "audio": {
    "dir": "audio/", "count": len(clips), "format": "FLAC mono 8 kHz (lossless)",
    "source": "jwehlen-cell/yamnet-drone-detector detection-audio/ (real Shaw QST field detections, 2026-04-09/14/15)",
    "note": "Resampled 16k->8k (GANON-native, matches the quiet-room fixture). GANON resamples to 8k internally anyway, so this equals the live validator's result on the 16k candidate."
  },
  "ground_truth": {"drone_present": True, "every_clip_should": "confirm", "non_fire_is": "recall_miss"},
  "ganon_run": {
    "version": "ganon-v6p (Phantom)", "config": "ganon_config_8.2s.json",
    "detection_config": "drone_8.2WAV.json", "template_bank": "templates_drones_2temps.npz",
    "tp_gate": "RandomForest, threshold 0.60", "scoring": "GanonDetector.detect(pcm16, 8000) per chunk",
    "windows": {"5s": "production candidate size (legacy)", "10s": "deployed validator window (WINDOW_BURSTS=2, validator:win10s-v1)"}
  },
  "results": {w: {
      "clips": res[w]["clips"],
      "confirmed": res[w]["confirmed"],
      "recall": round(res[w]["confirmed"] / max(1, res[w]["clips"]), 3),
      "chunks": res[w]["chunks"], "fired_chunks": res[w]["fired_chunks"],
      "top_max_corr": sorted(res[w]["corrs"], reverse=True)[:5],
    } for w in WINDOWS},
}
json.dump(summary, open(f"{OUT}/summary.json", "w"), indent=2)
print("\n=== RECALL ===")
for w in WINDOWS:
    print(f"  {w}: {res[w]['confirmed']}/{res[w]['clips']} ({summary['results'][w]['recall']*100:.0f}%)  fired_chunks={res[w]['fired_chunks']}/{res[w]['chunks']}")
print(f"\nfixture -> {OUT}")
