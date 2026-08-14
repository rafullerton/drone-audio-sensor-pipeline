# Detector (stage 1) — REAL: Angels Envy (YAMNet embeddings + trained head) as
# the fast first pass on 16 kHz. TF 2.21 / keras 3.14. YAMNet is baked at build
# (no tfhub.dev egress at runtime) and loaded offline from DETECTOR_YAMNET_PATH.
FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
# Security: patch build tooling (clears pip/wheel/jaraco.context language CVEs).
RUN pip install --no-cache-dir --upgrade pip wheel jaraco.context
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Bake YAMNet into the image (build has egress; runtime does not). Download via
# TF Hub to a temp cache, then copy the SavedModel dir to a fixed path.
RUN TFHUB_CACHE_DIR=/tmp/tfhub python -c "import tensorflow_hub as hub; hub.load('https://tfhub.dev/google/yamnet/1'); print('yamnet cached')" \
    && d="$(dirname "$(find /tmp/tfhub -name saved_model.pb | head -1)")" \
    && echo "baking yamnet from $d" && mkdir -p /app/models && cp -r "$d" /app/models/yamnet \
    && test -f /app/models/yamnet/saved_model.pb && rm -rf /tmp/tfhub

COPY models/ ./models/
COPY src/ ./src/
ENV PYTHONPATH=/app/src
ENV DETECTOR_PRIMARY_MODEL=angels-envy
ENV DETECTOR_YAMNET_PATH=/app/models/yamnet
ENV AE_MODEL_PATH=/app/models/drone_classifier_binary.keras
CMD ["python", "-m", "detector.main"]
