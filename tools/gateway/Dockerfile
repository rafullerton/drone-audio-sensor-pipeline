# Middle-man burst gateway — lean, single-process, deploy anywhere.
#
# Build:  docker build -t burst-gateway:v1 .
# Run:    docker run -p 8080:8080 --env-file .env burst-gateway:v1
FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    GATEWAY_PORT=8080
EXPOSE 8080

# Lightweight liveness; orchestrators can also probe /readyz.
HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=2).status==200 else 1)"

CMD ["python", "-m", "gateway.main"]
