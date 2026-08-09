# Threat Model — Drone Audio Sensor Pipeline

An [OWASP Threat Dragon](https://owasp.org/www-project-threat-dragon/) **v2** STRIDE
model of the end-to-end system: Android field sensors + a government RedVox/ENSCO feed
stream signed audio into Azure US Government, where the quad detectors (Angels Envy /
Specter‑16k) + GANON validation and the separate OWA (Thrifty) path converge on Redis
detections and fan out to TAK, Cosmos, the Bloodhound tracker, the admin dashboard, and
the co‑tenant QST web app. A Stillhouse on‑device edge plane posts signed decisions that
bypass the cloud cascade.

The repository also contains a **not-yet-deployed** Blob Finalizer redesign.
Its additional landing/recovery/ledger/catalog/routing threats and deployment
gates are documented in
[`BLOB_FINALIZER_ADDENDUM.md`](BLOB_FINALIZER_ADDENDUM.md). They remain separate
from the generated deployed-system register until rollout is explicitly
approved and the Threat Dragon diagram is regenerated.

## Files
- **`drone-audio-threat-model.json`** — the Threat Dragon model. Open it in the
  [Threat Dragon desktop app](https://github.com/OWASP/threat-dragon/releases) or the
  web app via **Open an existing threat model → From file**.
- **`BLOB_FINALIZER_ADDENDUM.md`** — pre-cutover STRIDE review for the
  not-yet-deployed durable Blob/drop adapter, raw recovery, source ledger,
  catalog fencing, and archiver routing interlock.
- **`generate.py`** — regenerates the model (`python3 generate.py drone-audio-threat-model.json`).
  Edit the elements/threats there rather than hand‑editing the JSON, so the DFD stays
  reproducible. Validated against `threat-dragon-v2.schema.json` (the only schema flags
  are the `strokeDasharray: null` OpenAPI‑`nullable` artifact, which TD's own shipped
  example also produces — 0 real errors).

## Scope (one STRIDE diagram)
**25 elements** — 6 external actors (field phones, gov feed, Stillhouse edge, ops/admin
user, QST operator, TAK client), 14 processes (ingest/site‑router, signed mgmt `/v1/*`,
gov dispatch + KEDA worker, detector, GANON validator, Thrifty, voice sidecar, quad +
OWA archivers, Bloodhound tracker, tak_publisher, admin, QST backend), and 5 stores
(Redis rings/candidates/detections/tracks, Cosmos, Blob archive, Storage Queue, Cosmos qst_*).

**3 trust boundaries** — public internet/edge → Azure Gov ingress · external operators →
cloud · co‑tenant (QST).

## Threat register — 36 threats across 20 elements
| STRIDE | # | | Severity | # |
|---|---|---|---|---|
| Spoofing | 7 | | High | 14 |
| Tampering | 11 | | Medium | 19 |
| Repudiation | 3 | | Low | 3 |
| Information disclosure | 7 | | | |
| Denial of service | 5 | | | |
| Elevation of privilege | 3 | | | |

Each threat carries a concrete mitigation grounded in the system as built (JWS device
signing + pending‑approval enrollment, server‑side site stamping, memory‑only network‑
isolated Redis, `fail_closed` voice stripping, private blob containers, poison→quarantine,
codename sanitization, role/Entra‑gated admin, QST co‑tenant isolation, etc.). Highlights
of the still‑`Open` items worth review:

- **PII / voice in audio** (Redis in‑memory rings, Blob archive) — mitigated by the voice
  sidecar + `fail_closed` + private containers, but it is the highest‑value data class.
- **Co‑tenant QST** reads the core Redis audio rings and shared Cosmos detections — the
  main cross‑tenant exposure surface.
- **Device spoofing / rogue enrollment** — the trust anchor for the whole pipeline; rests
  on JWS signing + the White Dog pending‑approval gate.
- **Edge decisions bypass the cascade** — signed `/v1/detections` land straight at
  convergence, so the device signature is the only gate.

Source of truth for the architecture: `docs/Data_Flow_Azure.svg` and `docs/LLM_CONTEXT.md`.
