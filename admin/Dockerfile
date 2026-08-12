# Admin dashboard. Local default reads the Redis detections stream + derives
# devices; set ADMIN_DETECTIONS_SOURCE=cosmos + ADMIN_DEVICES_SOURCE=iothub for
# prod (add azure-cosmos/azure-identity/azure-iot-hub to requirements).
FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
# Security: patch build tooling (clears pip/wheel/jaraco.context language CVEs).
RUN pip install --no-cache-dir --upgrade pip wheel jaraco.context
WORKDIR /app
# ca-certificates for the azure-iot-hub SDK (msrest/requests use the system CA
# store; slim's is incomplete -> "unable to get local issuer certificate" against
# the Gov IoT Hub endpoint).
# ca-certificates (IoT Hub CA, see below) + libgomp1 for scikit-learn/scipy
# numerical kernels (the Replay tab runs GANON in a subprocess).
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
# GANON package for the Replay tab (de-vendored, staged from ganon-v4 at build —
# gitignored, same as the validator). ganon_replay.py runs as a subprocess.
COPY ganon_v4_pkg/ ./ganon_v4_pkg/
# Navi's local_white engine — a DIFFERENT GANON engine, not a config of the v4
# one (ganon_v4_pkg has no ganon_cli_local_white.py). Staged into this context by
# scripts/deploy_service.sh; ~4.4 MB.
COPY navi_ganon_pkg/ ./navi_ganon_pkg/
# template.npz is GENERATED, not committed — navi/Dockerfile does the same. Without
# it the Navi backend would fail only when an operator clicked it; the load check
# turns that into a build failure instead (a failed build leaves admin on its
# current image, it does not take the app down).
RUN cd /app/navi_ganon_pkg \
    && python json_to_npz.py template.json template.npz \
    && python -c "import sys; sys.path.insert(0,'.'); from template_bank_io import load_template_bank; \
b=load_template_bank('template.npz'); print('navi template.npz OK:', len(b), 'templates')"
ENV PYTHONPATH=/app/src
ENV ADMIN_REPLAY_PKG_ROOT=/app/ganon_v4_pkg \
    ADMIN_REPLAY_NAVI_PKG_ROOT=/app/navi_ganon_pkg \
    MPLBACKEND=Agg
# Point requests/msrest (azure-iot-hub) at the system CA bundle instead of
# certifi — the Gov IoT Hub chain verifies against the system store (as aiohttp/
# Cosmos already does) but not the bundled certifi.
ENV REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
ENV ADMIN_HOST=0.0.0.0
ENV ADMIN_PORT=8080
EXPOSE 8080
CMD ["python", "-m", "admin.main"]
