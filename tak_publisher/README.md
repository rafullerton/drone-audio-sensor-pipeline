# TAK publisher

The operator-dissemination tail. Consumes confirmed detections from the Redis
`detections` stream, converts each to a Cursor-on-Target (CoT) XML event, dedupes
by detection id, and writes it to a sink.

```
detections ─▶ tak_publisher ──CoT──▶ sink (drop | file | tak)
```

## Sinks

- **`drop`** (default) — builds the CoT and **logs what it would send; no
  network.** Use until a TAK endpoint exists, so detections can be watched
  flowing all the way through without a server.
- **`file`** — writes each CoT XML to `TAKPUB_FILE_DIR` for inspection / offline
  TAK import.
- **`tak`** — persistent TLS socket to a TAK server (mutual-TLS), reconnect with
  backoff. Built and ready; activate when you have an endpoint:
  ```bash
  TAKPUB_SINK=tak TAKPUB_TAK_HOST=tak.example.us TAKPUB_TAK_PORT=8089 \
  TAKPUB_TAK_CLIENT_CERT=client.pem TAKPUB_TAK_CLIENT_KEY=client.key \
  TAKPUB_TAK_CA_CERT=ca.pem python -m tak_publisher.main
  ```
  In Azure, store the certs in Key Vault and mount them as Container App secrets.

A detection is acked only after the sink reports success, so a failed TAK write
leaves it for redelivery (drop/file always succeed).

## Run locally (drop sink)

```bash
cd tak_publisher
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# with a Redis whose `detections` stream is fed by the validator:
PYTHONPATH=src python -m tak_publisher.main --redis-url redis://localhost:6379/0 --sink drop
```

CoT type/stale/group are configurable (`TAKPUB_COT_*`); defaults match the GCP
publisher (`a-u-A`, 180 s stale, group `Cyan`). Remarks carry the AE peak/score
and the validator correlation. It reads only `detections` — the Specter branch's
`detections_specter` never reaches TAK. Deployed sink today: `tak` → the
internal test `tak_receiver` (admin TAK tab); point `TAKPUB_TAK_HOST` at a real
TAK server for production.

## Layout
```
src/tak_publisher/
  config.py     env config (TAKPUB_*)
  consumer.py   read the detections stream
  cot.py        detection -> CoT XML (ported from GCP)
  sinks.py      DropSink / FileSink / TakSink (TLS) + factory
  dedup.py      detection-id LRU
  pipeline.py   consume -> dedup -> build -> sink -> ack; main.py
```
