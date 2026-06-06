# Validator — Ganon v4 (cascade stage 2)

The independent second opinion. Consumes AE **candidates** from
`detection_candidates`, runs **Ganon v4** (spectrogram template-matching — a
different modality from the YAMNet-based AE) on the native audio, and publishes
only **confirmed** detections to `detections`.

```
detection_candidates ─▶ validator (Ganon v4, CPU-heavy) ──confirm──▶ detections
```

**Why a separate service:** Ganon is CPU-heavy and slow, so it must not sit in
the AE fast path. It runs with **bounded concurrency** per replica
(`MAX_CONCURRENCY`) and scales OUT via more replicas (KEDA on candidate backlog).
Candidate volume is far lower than burst volume, so a small fleet keeps up — and
AE's throughput is never coupled to Ganon's latency.

**Why it matters:** Ganon catches AE false positives. Because it's a different
modality, agreement is a genuine second opinion, not a correlated re-vote — the
"verify on native audio before alerting" gate.

## Run locally (mock Ganon, no Ganon runtime)

```bash
cd validator
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
PYTHONPATH=src python -m validator.main --redis-url redis://localhost:6379/0 --ganon-mode mock
```

The mock confirms via autocorrelation harmonicity (drone periodicity present →
confirm; broadband noise → reject). For the real Ganon, set:

```bash
VALIDATOR_GANON_CMD="python /opt/argos-ganon/ganon_cli.py --wav {wav} --json {out}"
# {wav}=burst audio, {out}=summary JSON; confirms if max Correlation >= GANON_CONFIRM_CORRELATION
```

## Verified
- Real-drone candidates → Ganon correlation ~0.84 → **CONFIRMED** → detections.
- Forced AE false positives on noise → Ganon correlation ~0.008 → **REJECTED** →
  0 detections. The veto works.

## Layout
```
src/validator/
  config.py     env config (VALIDATOR_*)
  consumer.py   read candidates (audio + AE evidence)
  ganon.py      RealGanon (subprocess CLI) + MockGanon (autocorr) + factory
  publisher.py  XADD confirmed detection (AE evidence + Ganon verdict)
  pipeline.py   bounded-concurrency validate -> confirm; main.py
```
