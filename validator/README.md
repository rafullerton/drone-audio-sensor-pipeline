# Validator — Kilo Lani (cascade stage 2)

Confirms the detector's first pass. Consumes AE **candidates** from
`detection_candidates`, runs **Kilo Lani** (the Argos spectrogram CNN) on the
candidate audio, and publishes only **confirmed** detections to `detections`.

```
detection_candidates ─▶ validator (Kilo Lani, CPU-heavy) ──confirm──▶ detections
```

**Why a separate service:** the CNN is CPU-heavy and slow, so it must not sit in
the AE fast path. It runs with **bounded concurrency** per replica
(`MAX_CONCURRENCY`) and scales OUT via more replicas (KEDA on candidate backlog).
Candidate volume is far lower than burst volume, so a small fleet keeps up — and
AE's throughput is never coupled to the validator's latency.

**Why it matters:** the validator catches AE false positives — the "verify on
native audio before alerting" gate. A genuinely independent-modality template
matcher (GANON v4) runs as its own standalone service in a separate repo
(`jwehlen-cell/ganon-v4`); it is **not** a backend of this process.

## Run locally (mock validator, no TensorFlow)

```bash
cd validator
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
PYTHONPATH=src python -m validator.main --redis-url redis://localhost:6379/0 --backend mock
```

The mock confirms via autocorrelation harmonicity (drone periodicity present →
confirm; broadband noise → reject). The deployed backend is Kilo
(`VALIDATOR_BACKEND=kilo`, the default), which bakes the `.keras` from `models/`.

## Verified
- Real-drone candidates → Kilo confirms → detections.
- Forced AE false positives on noise → Kilo rejects → 0 detections. The veto works.

## Layout
```
src/validator/
  config.py        env config (VALIDATOR_*)
  consumer.py      read candidates (audio + AE evidence)
  backends.py      KiloValidator factory + MockValidator (autocorr) + ValidationResult
  kilo_validator.py  Kilo Lani spectrogram CNN
  publisher.py     XADD confirmed detection (AE evidence + validator verdict)
  pipeline.py      bounded-concurrency validate -> confirm; main.py
```
