# Admin dashboard. Local default reads the Redis detections stream + derives
# devices; set ADMIN_DETECTIONS_SOURCE=cosmos + ADMIN_DEVICES_SOURCE=iothub for
# prod (add azure-cosmos/azure-identity/azure-iot-hub to requirements).
FROM python:3.11-slim
WORKDIR /app
# ca-certificates for the azure-iot-hub SDK (msrest/requests use the system CA
# store; slim's is incomplete -> "unable to get local issuer certificate" against
# the Gov IoT Hub endpoint).
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
ENV PYTHONPATH=/app/src
# Point requests/msrest (azure-iot-hub) at the system CA bundle instead of
# certifi — the Gov IoT Hub chain verifies against the system store (as aiohttp/
# Cosmos already does) but not the bundled certifi.
ENV REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
ENV ADMIN_HOST=0.0.0.0
ENV ADMIN_PORT=8080
EXPOSE 8080
CMD ["python", "-m", "admin.main"]
