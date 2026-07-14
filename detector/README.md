# Detector — Angels Envy Triple Oak (cascade stage 1)

The fast primary. Scores every 5-second burst off the Redis `audio_bursts`
stream with the **Angels Envy** head (YAMNet embeddings + trained binary
head), applies a seconds-over-threshold gate with per-device suppression, and
publishes **candidates** (audio + AE evidence) to `detection_candidates`. It does
**not** run the validator — that's the separate `validator/` service, so the
slow second opinion never stalls ingestion.

```
audio_bursts ─▶ detector (AE, fast) ──gate fires──▶ detection_candidates ─▶ validator
```

- **Site routing — Quad (Angels Envy) vs OWA (Thrifty), NEW:** the detector is a
  per-burst **site router**. Sites listed in `DETECTOR_OWA_SITES` (comma-sep,
  **empty by default**) score with the **Thrifty** OWA/Shahed head; all other
  sites use Angels Envy. Empty list ⇒ every burst is Quad and Thrifty is **never
  loaded** (its `onnxruntime`/`librosa` deps import lazily), so a pure-Quad
  deployment is byte-for-byte unchanged. Thrifty = vendor `yamnet_1.4.3.40` ONNX
  (YAMNet MobileNet, 256-mel log-mel frontend, outputs `[UAS, OWA]`;
  `drone_score`=OWA). `models/thrifty.py` + `models/router.py`.

  ```
  burst(site) ─▶ router ─┬─ site ∈ DETECTOR_OWA_SITES ─▶ Thrifty (OWA)  ─┐
                         └─ else ───────────────────────▶ Angels Envy ─┴─▶ gate ─▶ candidates
  ```

  ⚠ Not yet production-calibrated: Thrifty's 256-mel preprocessing was
  reverse-engineered (no vendor spec shipped) and the OWA threshold isn't tuned
  on a clean eval set; OWA candidates currently share the GANON quad validator.
  Safe because dormant until a site is added to `DETECTOR_OWA_SITES`.

- **Loudness floor ("Triple Oak", production default):** a **−50 dBFS RMS**
  pre-scoring floor (`DETECTOR_RMS_FLOOR_DBFS`, `model_version=triple-oak`)
  skips near-silent bursts so neither model hallucinates a drone in a quiet-room
  noise floor (real drones ~−28 dBFS; quiet rooms ~−67). Disable with `-120`.
- **Sample-rate gate:** `DETECTOR_MIN_SAMPLE_RATE` (default 0 = off) drops
  bursts below the given rate — the **Specter** deployment
  (`drone-audio-detector-16k`, consumer group `detector-16k`) sets `16000` so
  8 kHz sources (gov, Shaw) skip the 16 k branch and only the prod detector
  scores them.
- **16 kHz preferred, 8 kHz fallback.** Consumes `audio_bursts` (16k, YAMNet's
  native rate); the AE adapter upsamples lower rates to 16 kHz.
- **Gate** (ported from GCP inference): fires when seconds-of-over-threshold
  audio in the window reach `MIN_SECONDS_OVER` (default 5 = one strong burst),
  then suppresses the device for 30 s (env `DETECTOR_SUPPRESSION_WINDOW_SECONDS`
  — note the prefix: config.py's `_env()` helper prepends `DETECTOR_` to every
  name it's given, so the bare `SUPPRESSION_WINDOW_SECONDS` is silently
  ignored; that exact mistake ran the fleet at the old 60 s default from
  2026-07-11 to 2026-07-14. Lowered from 60 so an in-range drone re-fires
  every half-minute, feeding the tracker a vertex per pass).

## Run locally (mock AE, no TensorFlow)

```bash
cd detector
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# with a Redis that has audio_bursts (from the simulator or ingest):
PYTHONPATH=src python -m detector.main --redis-url redis://localhost:6379/0 --primary-mode mock
```

`--primary-mode auto` uses the real Angels Envy when TensorFlow + the head
artifact are present, else falls back to mock. For the real head:
`pip install tensorflow tensorflow-hub` and set `DETECTOR_AE_MODEL_PATH` to the
`drone_classifier_binary.keras`.

## Verified
End-to-end (mock AE): real drone bursts → AE ~0.999 → candidates; noise ignored.
With a low threshold to force AE false positives, candidates flow to the
validator which vetoes them (see `validator/`).

## Layout
```
src/detector/
  config.py            env config (DETECTOR_*)
  consumer.py          stream read (16k pref / 8k fallback) + FLAC decode
  gate.py              per-device smoothing + suppression (Redis)
  candidate_publisher.py   XADD candidate (audio + AE evidence)
  models/  base, mock (band-energy), angels_envy (real YAMNet head + factory)
  pipeline.py / main.py
```
