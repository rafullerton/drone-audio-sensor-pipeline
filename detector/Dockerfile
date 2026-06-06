# Detector (stage 1) — REAL: Kilo Lani spectrogram CNN (primary) on 8 kHz.
# TF 2.21 / keras 3.14 (the version the Kilo .keras was saved with). The Angels
# Envy (YAMNet) head is kept selectable but YAMNet/TF-Hub is no longer baked.
# A build-time self-test asserts the reimplementation matches the original Kilo.
FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY models/ ./models/
COPY src/ ./src/
COPY kilo_selftest.py .
ENV PYTHONPATH=/app/src
# Verify Kilo numerics match the original detector (fails build on mismatch).
RUN python kilo_selftest.py
ENV DETECTOR_PRIMARY_MODEL=kilo
ENV KILO_MODEL_PATH=/app/models/Kilo_Lani_v9_APR202026.keras
CMD ["python", "-m", "detector.main"]
