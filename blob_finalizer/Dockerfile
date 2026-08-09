# Build from the repository root:
#   docker build -f blob_finalizer/Dockerfile .

# Fetch only the versioned Silero model data. The runtime uses onnxruntime and
# does not carry torch or the silero Python package.
FROM python:3.11-slim AS vad
RUN pip install --no-cache-dir --no-deps "silero-vad>=5,<6"
RUN onnx="$(find / -name silero_vad.onnx 2>/dev/null | head -1)" \
    && test -n "$onnx" \
    && mkdir -p /model \
    && cp "$onnx" /model/silero_vad.onnx

FROM python:3.11-slim
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends libgomp1 libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY blob_finalizer/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir --upgrade pip setuptools wheel \
    && pip install --no-cache-dir -r requirements.txt

COPY --from=vad /model/silero_vad.onnx /app/models/silero_vad.onnx
COPY blob_finalizer/src/ ./src/
COPY archiver/src/archiver/ ./src/archiver/
COPY ast_filter/src/ast_filter/ ./src/ast_filter/
COPY gov_receiver/geo_site.py ./src/geo_site.py
COPY gov_receiver/source_contract.py ./src/gov_receiver/source_contract.py

ENV PYTHONPATH=/app/src
ENV FINALIZER_SILERO_MODEL_PATH=/app/models/silero_vad.onnx
CMD ["python", "-m", "blob_finalizer.worker"]
