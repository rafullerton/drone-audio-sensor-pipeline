# Validator (stage 2). Default backend: Kilo Lani spectrogram CNN, which confirms
# the AE first pass; the Kilo .keras is baked from models/ (TF 2.21). Ganon (the
# argos template matcher vendored at /app/ganon_pkg) stays selectable via
# VALIDATOR_BACKEND=ganon + GANON_CMD — the independent-modality second opinion.
# Mock (autocorrelation) is the no-model fallback.
FROM python:3.11-slim
WORKDIR /app
# libgomp for TF / scipy / scikit-image numerical kernels.
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY models/ ./models/
COPY ganon_pkg/ ./ganon_pkg/
COPY src/ ./src/
ENV PYTHONPATH=/app/src
ENV VALIDATOR_BACKEND=kilo
ENV VALIDATOR_KILO_MODEL_PATH=/app/models/Kilo_Lani_v9_APR202026.keras
CMD ["python", "-m", "validator.main"]
