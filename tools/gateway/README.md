# Burst Gateway — phone → ingest middle-man relay

A tiny, fast, deploy-anywhere relay that sits between a **phone fleet** and the
pipeline's public `ingest` endpoint. Phones POST 5-second FLAC bursts to the
gateway (in their own cloud/VPC); the gateway forwards each burst to `ingest`
under a single `PREFIX-*` gateway token.

```
 phones ──HTTPS POST /v1/bursts──▶  GATEWAY (this, anywhere)  ──HTTPS──▶  ingest ──▶ pipeline
   own per-device inbound token        swaps in the ONE upstream            (Azure Gov)
                                        PREFIX-* pipeline token
```

It speaks the **same `POST /v1/bursts` contract** the phone already uses, so
adopting it is a phone *config* change (point the phone's ingest URL at the
gateway), **not a rebuild**.

The gateway is **opaque to device signing**. It forwards the `X-Device-JWS`
header **verbatim** on `/v1/bursts` and synchronously proxies the device-signed
management plane —
`/v1/enrollment/{challenge,register,status,rotate}`, `/v1/soh`, and
`/v1/device-config` — straight through to `ingest`. It **never parses or mints
signatures**; all verification happens at `ingest`.

## Why a middle-man (the credential split)

The high-value **pipeline token lives only in the gateway**. Phones hold their
own **inbound** tokens (per-device, same owner model as ingest). So:

- A **compromised phone** never exposes the pipeline credential — you rotate that
  phone's inbound token (or drop it from `GATEWAY_INBOUND_TOKENS`); the upstream
  `PREFIX-*` token is untouched and never left the gateway.
- The phone fleet talks only to infra **you** run in **their** cloud; only the
  gateway needs reach to Azure Gov `ingest`.
- The gateway buffers/absorbs brief upstream outages for the whole fleet instead
  of every phone retrying independently.

## Latency: built to add almost none

- **Async accept.** The handler authenticates, validates, enqueues (microseconds)
  and returns **`202`** — the phone **never blocks on the upstream hop**. A pool of
  workers drains the queue and forwards immediately.
- **Warm keep-alive pool to ingest.** Persistent connections (`GATEWAY_KEEPALIVE_CONNS`)
  mean **no per-burst TLS handshake** — the gateway→ingest leg is one round-trip,
  not a fresh handshake each time.
- **Pure pass-through.** No decode/re-encode — the FLAC body is forwarded
  verbatim, so per-burst CPU is ~0.
- **uvloop + httptools**, access-log off — minimal event-loop + parse overhead.
- **Deploy it close to the phones** (same region/VPC) so the phone→gateway leg is
  LAN/regional (single-digit ms). The gateway→ingest RTT to Azure Gov is
  unavoidable but is paid once per burst over a kept-warm connection.

Net added latency on the phone's path ≈ the phone↔gateway RTT + sub-ms of work.

## Sizing — sleek and cheap

The work is **I/O-bound, not CPU-bound**: receive ~80–160 KB, enqueue, async POST.
One core (asyncio) handles thousands of concurrent connections, so **network is the
limit, not CPU**. A single small instance covers a large fleet:

| Fleet | Bursts/s | Throughput (in+out) | Fits on |
|--:|--:|--:|---|
| 100 phones | ~20 | ~4 MB/s | smallest instance, idle CPU |
| 1000 phones | ~200 | ~40 MB/s (~320 Mbps) | one small instance (NIC-bound) |

**Memory** is dominated by the bounded queue: `QUEUE_MAX × ~160 KB` + ~100 MB
Python/uvicorn baseline. `QUEUE_MAX=1000` ≈ 160 MB queue → **512 MB** comfortable;
small fleets can set `QUEUE_MAX=200` (~32 MB) and run in **256 MB**.

**Recommended (cheapest first):**
- **Serverless container** (scale-to-near-zero, pay-per-use): **0.25–0.5 vCPU /
  256–512 MB** on Cloud Run · App Runner / Fargate · Azure Container Apps · Fly.io.
- **Small VM** (if you want a fixed box in the phones' VPC): AWS **t4g.micro** (~$6/mo)
  / GCP **e2-micro** (~$6/mo, often free-tier) / Azure **B1s** (~$8/mo). Bump to the
  `small`/`B1ms` tier (2 GB) only if you raise `QUEUE_MAX`.

Start at the smallest tier. The gateway is **stateless** (only the in-memory
buffer is local), so if one box's NIC/egress ever saturates, scale **horizontally**
— run N gateways behind a load balancer; each keeps its own buffer.

### Data cost — only egress counts

- **In-memory queue: not billed.** Buffering is RAM in the instance you already
  pay for — no per-byte charge. A bigger `QUEUE_MAX` only implies a bigger memory
  tier (flat compute cost), not a data charge.
- **Ingress (phones → gateway): free** (no cloud charges inbound transfer). The
  gateway **never writes to storage** (forward-and-discard, RAM only), so **no
  storage cost** either.
- **The one billed byte-movement is egress (gateway → ingest)** — the full audio
  volume leaving the gateway's cloud. Continuous 16 kHz FLAC is **~1.5 GB/day per
  phone**, so **~150 GB/day (~4.5 TB/mo) at 100 phones ≈ ~$400/mo** at ~$0.09/GB;
  **~45 TB/mo at 1000 phones ≈ ~$3–4k/mo**. Linear in fleet size — at scale this
  egress can be the gateway's **dominant** cost.

> Note this egress is a cost **direct** phone→ingest avoids (phones aren't in a
> cloud; Azure ingress is free) — it's the price of the credential split +
> buffering. Cut it by running the gateway in the **same cloud+region as ingest**
> (intra-region egress is free/cheap) or via a committed-use/interconnect egress
> discount.

## Run it

```bash
cp .env.example .env          # fill in UPSTREAM_URL, UPSTREAM_TOKEN, INBOUND_TOKENS
docker build -t burst-gateway:v1 .
docker run -p 8080:8080 --env-file .env burst-gateway:v1
# or locally:  PYTHONPATH=src GATEWAY_UPSTREAM_URL=… python -m gateway.main
```

Deploy the image on any container platform (Cloud Run / App Runner / Container
Apps / Fly / k8s) or a VM (systemd unit running the same `docker run`). It needs
only outbound network reach to `ingest` and an open inbound port for the phones.

### Point the phones at it (no rebuild)

Set each phone's ingest URL to the gateway and give it its **inbound** token.
With the IoT Hub gone (decommissioned 2026-06-20), this now ships via the
device-signed config plane: the phone polls `POST /v1/device-config` (proxied
through the gateway to `ingest`), which returns the Azure-signed operational
config it applies at runtime.

The gateway then swaps that inbound token for the upstream `PREFIX-*` pipeline
token. Provision the upstream token once in `ingest`'s allowlist as a `PREFIX-*`
owner covering the fleet's device ids (see the pipeline README, *Issue an ingest
token*).

## Configuration (env, prefix `GATEWAY_`)

| Var | Default | Purpose |
|---|---|---|
| `UPSTREAM_URL` | — | the pipeline `ingest` `/v1/bursts` URL |
| `UPSTREAM_TOKEN` | — | the **single** `PREFIX-*` pipeline bearer token (lives only here) |
| `VERIFY_TLS` | `true` | verify the upstream TLS cert |
| `INBOUND_TOKENS` | — (open) | JSON `{token: owner}` for phone→gateway auth; owner = exact id / `PREFIX-*` / `*` |
| `DEVICE_PREFIX` | — (any) | refuse to relay `x-device-id` outside this prefix |
| `QUEUE_MAX` | `1000` | bounded buffer (drop-oldest when full) |
| `WORKERS` | `16` | concurrent upstream relays |
| `KEEPALIVE_CONNS` | `32` | warm connections held to ingest |
| `MAX_RETRIES` | `4` | upstream retries (exp backoff + jitter) before drop |
| `MAX_BODY_BYTES` | `2000000` | reject oversized bodies |
| `PORT` | `8080` | listen port |

## Endpoints

- `POST /v1/bursts` — same contract as ingest; inbound-auth + prefix check → enqueue → `202`. `X-Device-JWS` forwarded verbatim.
- `POST /v1/enrollment/{challenge,register,status,rotate}`, `POST /v1/soh`, `POST /v1/device-config` — synchronously proxied to ingest (opaque pass-through; no signing here).
- `GET /healthz` — liveness.
- `GET /readyz` — `200` when upstream URL+token are set (else `503`), with queue depth.
- `GET /metrics` — JSON counters: `received / forwarded / rejected_upstream /
  dropped_full / dropped_retries / queue_depth`.

## Notes

- **Not in this repo's Terraform or CI** — it runs in the phones' cloud, not the
  Azure deployment. Build/deploy it wherever the fleet lives.
- TLS: terminate phone-facing TLS at the gateway (or its platform's ingress). The
  gateway always uses HTTPS to `ingest` (`VERIFY_TLS=true`).
- Tests: `PYTHONPATH=src pytest tests/`.
