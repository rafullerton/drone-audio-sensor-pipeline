# Validator (stage 2). Production backend: **GANON v4** (independent-modality
# template match + RandomForest TP/FP gate), staged from the ganon-v4 repo into
# /app/ganon_v4_pkg and run as the validator. Kilo Lani (spectrogram CNN, baked
# .keras) stays selectable via VALIDATOR_BACKEND=kilo; mock (autocorrelation) is
# the no-model fallback.
FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
# Security: patch build tooling (clears pip/wheel/jaraco.context language CVEs).
RUN pip install --no-cache-dir --upgrade pip wheel jaraco.context
WORKDIR /app
# libgomp for TF / scipy / scikit-image / scikit-learn numerical kernels.
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY models/ ./models/
COPY ganon_v4_pkg/ ./ganon_v4_pkg/
COPY src/ ./src/
ENV PYTHONPATH=/app/src
ENV VALIDATOR_BACKEND=ganon-v4
ENV VALIDATOR_GANON_V4_ROOT=/app/ganon_v4_pkg
ENV VALIDATOR_KILO_MODEL_PATH=/app/models/Kilo_Lani_v9_APR202026.keras
CMD ["python", "-m", "validator.main"]
