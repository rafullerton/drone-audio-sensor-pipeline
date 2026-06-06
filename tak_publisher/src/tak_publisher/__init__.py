"""TAK publisher — the operator-dissemination tail of the pipeline.

Consumes confirmed detections from the Redis ``detections`` stream, converts each
to a Cursor-on-Target (CoT) XML event, dedupes by detection id, and writes it to
a sink.

    detections ──▶ tak_publisher ──CoT──▶ sink (drop | file | tak)

Sinks:
  * **drop** (default) — builds the CoT and logs what it *would* send; no
    network. Used until a TAK endpoint exists, so detections can be watched
    flowing through without a server.
  * **file** — writes each CoT XML to a directory for inspection / offline TAK
    import.
  * **tak** — persistent TLS socket to a TAK server (built, inactive until an
    endpoint + credentials are configured).
"""

__version__ = "0.1.0"
