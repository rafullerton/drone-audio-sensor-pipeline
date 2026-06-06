# `review/` — operator review plane (the QST analog)

A single-process **SPA + API** that gives an analyst three QST capabilities over
the Azure data plane, modeled on Argos **QST** ("Quick Spectrogram Tool"). One
FastAPI app serves the static SPA *and* `/api/*` *and* the live WebSocket — QST's
own monolith shape — reading the **Redis** data plane for live audio and
**Cosmos** (or Redis, locally) for detections + the signature library.

## Capabilities

1. **Live spectral streaming** — `GET /api/ws/live?device_id=&site=`
   A WebSocket **fan-out tap** on the live audio stream (`audio_bursts_8k` by
   default). The server pushes each matching burst's **raw FLAC bytes**; the
   **browser** decodes + runs the **FFT** (client-side spectrogram, rolling
   tail — QST's `live_tail_incremental`). The server never computes spectra.
   **Critical:** the tap does `XREAD` from `$` — it is *not* a consumer group,
   so it can never steal/ACK bursts away from `detector`/`archiver`. Audio stays
   memory-only (no disk).

2. **Signature library** — `GET/POST/DELETE /api/signatures`
   The one piece of **app-owned, durable, mutable** state (why QST needs SQL).
   Local: in-memory. Prod: a **separate Cosmos container** (`signatures`,
   partition `/site`, **no TTL** — signatures persist, unlike TTL'd detections).
   Records carry a signal time/freq box, a shift box, and label fields
   (`signalType`/`sourceType`, served from `/api/config/label-fields`).

3. **Detection browse / map / timeseries** —
   `/api/detections`, `/api/detections/facets`, `/api/map/detections`,
   `/api/map/detections/timeseries` over the detections store (Redis or Cosmos).
   **History tension:** the Cosmos detections container has a ~1 h TTL, so
   browse/map only sees the last hour — a real history view needs a
   longer-retention container or a bumped TTL (a data-layer decision).

## Local dev

```bash
cd review
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
docker compose up -d redis            # local Redis (no persistence)

# point the live tap at the always-present 16k stream if no resampler is running:
REVIEW_LIVE_STREAM=audio_bursts PYTHONPATH=src python -m review.main
# → http://localhost:8080
```

Drive it with the rest of the cascade (so there are bursts + detections to see):

```
simulator → audio_bursts → detector → detection_candidates → validator → detections
                         → resampler → audio_bursts_8k        (feeds the live tap)
```

Detections default to the Redis `detections` stream; signatures default to
in-memory (create some in the **Signatures** tab).

## Config (env prefix `REVIEW_`)

| Var | Default | Notes |
|---|---|---|
| `REVIEW_REDIS_URL` | `redis://localhost:6379/0` | data plane |
| `REVIEW_LIVE_STREAM` | `audio_bursts_8k` | tap source; use `audio_bursts` for simulator-only |
| `REVIEW_DETECTIONS_SOURCE` | `redis` | `redis` (dev) or `cosmos` (prod) |
| `REVIEW_SIGNATURES_SOURCE` | `memory` | `memory` (dev) or `cosmos` (prod) |
| `REVIEW_COSMOS_ENDPOINT` | — | required when either source is `cosmos` |
| `REVIEW_COSMOS_DATABASE` | `drone` | |
| `REVIEW_COSMOS_CONTAINER` | `detections` | TTL'd detections container |
| `REVIEW_SIGNATURES_CONTAINER` | `signatures` | **no TTL**, partition `/site` |
| `REVIEW_REQUIRE_AUTH` | `false` | true → require Easy Auth (Entra) header |

## Prod / deploy

Deploys as a **Container App** (scale-to-zero HTTPS, like `admin`), reusing the
`drone-audio-ingest-id` managed identity (Cosmos Data Contributor) — passwordless
via `DefaultAzureCredential`. Needs a new Cosmos container `signatures`
(partition `/site`, **no** `default_ttl`). Not yet wired into
`infra/terraform/`.

**Optimize past QST:** QST serves its static bundle *through* the API with
`cache-control: no-store` (no CDN — ~850 KB through Python on every load). This
scaffold ships a dependency-free vanilla SPA so the cascade is demoable; for
production, build a Vite/React bundle and front the static assets with **Azure
Static Web Apps / CDN** (immutable caching), keeping only `/api/*` + the WS on
the Container App.

## Status

📝 **Scaffold.** End-to-end runnable locally (live tap, signature CRUD, detection
browse/map). Not yet: Cosmos `signatures` container in Terraform, a Container App
definition, the detections-history TTL decision, and the production SPA build.
