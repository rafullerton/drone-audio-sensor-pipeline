# Admin dashboard. Local default reads the Redis detections stream + derives
# devices; set ADMIN_DETECTIONS_SOURCE=cosmos + ADMIN_DEVICES_SOURCE=iothub for
# prod (add azure-cosmos/azure-identity/azure-iot-hub to requirements).
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
ENV PYTHONPATH=/app/src
ENV ADMIN_HOST=0.0.0.0
ENV ADMIN_PORT=8080
EXPOSE 8080
CMD ["python", "-m", "admin.main"]
