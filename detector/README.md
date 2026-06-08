# Detector — Angels Envy (cascade stage 1)

The fast primary. Scores every 5-second burst off the Redis `audio_bursts`
stream with the **clean Angels Envy** head (YAMNet embeddings + trained binary
head), applies a seconds-over-threshold gate with per-device suppression, and
publishes **candidates** (audio + AE evidence) to `detection_candidates`. It does
**not** run the validator — that's the separate, CPU-heavy `validator/` service, so the
slow second opinion never stalls ingestion.

```
audio_bursts ─▶ detector (AE, fast) ──gate fires──▶ detection_candidates ─▶ validator
```

- **16 kHz preferred, 8 kHz fallback.** Consumes `audio_bursts` (16k, YAMNet's
  native rate) if present, else `audio_bursts_8k`; the AE adapter upsamples to
  16 kHz either way.
- **Clean head, not hardneg** — `model_version=clean` by default.
- **Gate** (ported from GCP inference): fires when seconds-of-over-threshold
  audio in the window reach `MIN_SECONDS_OVER` (default 5 = one strong burst),
  then suppresses the device for `SUPPRESSION_WINDOW_SECONDS` (60).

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
