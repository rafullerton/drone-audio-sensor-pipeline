# Ganon v4 validator (stage 2) — REAL: argos-ganon spectrogram template matcher.
# The ganon package + Shaw template bank are vendored at /app/ganon_pkg; wrap.py
# bridges the CLI to the validator's {wav}/{out} contract. GANON_MODE=real +
# GANON_CMD point at it. Mock (autocorrelation) remains the fallback.
FROM python:3.11-slim
WORKDIR /app
# libgomp for scipy/scikit-image numerical kernels.
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ganon_pkg/ ./ganon_pkg/
COPY src/ ./src/
ENV PYTHONPATH=/app/src
CMD ["python", "-m", "validator.main"]
