# Angels Envy detector (stage 1) — REAL: YAMNet (TF Hub) + trained Keras head.
# YAMNet is baked into the image's TF Hub cache (downloaded at build); no runtime
# egress. The head .keras is copied in. PRIMARY_MODE=auto -> real when present.
FROM python:3.11-slim
WORKDIR /app
# TF needs libgomp; ca-certificates for the build-time TF Hub download.
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Bake YAMNet into the image (loaded from this cache at runtime, offline).
ENV TFHUB_CACHE_DIR=/app/tfhub_cache
RUN python -c "import tensorflow_hub as hub; hub.load('https://tfhub.dev/google/yamnet/1')"
COPY models/ ./models/
COPY src/ ./src/
ENV PYTHONPATH=/app/src
ENV AE_MODEL_PATH=/app/models/drone_classifier_binary.keras
CMD ["python", "-m", "detector.main"]
