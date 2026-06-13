# Voice-filter — long-running Container App (no ingress).
#
# Silero VAD (ONNX) speech-activity gate run on CPU via onnxruntime — no torch.
# The ~2 MB model is baked into the image (no runtime download). Forwards
# non-voice bursts to audio_bursts and drops voice bursts (XDEL + kind=voice
# Cosmos record). ~100-1000x cheaper per burst than the old AST transformer, so
# one small replica covers the whole fleet.

# --- stage 1: grab the versioned Silero VAD ONNX from the pip package ---
# --no-deps: we only want the bundled .onnx data file, not torch/onnxruntime.
FROM python:3.11-slim AS vad
RUN pip install --no-cache-dir --no-deps "silero-vad>=5,<6"
# Locate the bundled .onnx via the filesystem (importing the package needs torch).
RUN onnx="$(find / -name silero_vad.onnx 2>/dev/null | head -1)" \
    && test -n "$onnx" \
    && mkdir -p /m && cp "$onnx" /m/silero_vad.onnx \
    && ls -l /m/silero_vad.onnx

# --- stage 2: lean runtime (onnxruntime only) ---
FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
WORKDIR /app

# onnxruntime CPU needs libgomp (OpenMP).
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# Security: patch build tooling (pip/setuptools/wheel; setuptools carries
# jaraco.context) before installing deps — clears their language-level CVEs.
RUN pip install --no-cache-dir --upgrade pip setuptools wheel
RUN pip install --no-cache-dir -r requirements.txt

COPY --from=vad /m/silero_vad.onnx /app/models/silero_vad.onnx
COPY src/ ./src/

ENV PYTHONPATH=/app/src
ENV AST_VOICE_BACKEND=silero
ENV AST_SILERO_PATH=/app/models/silero_vad.onnx
CMD ["python", "-m", "ast_filter.main"]
