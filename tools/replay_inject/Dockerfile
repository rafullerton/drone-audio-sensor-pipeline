# Replay burst injector — runs as a one-off Container Apps Job inside the VNet.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libsndfile1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY inject.py .
ENTRYPOINT ["python", "inject.py"]
