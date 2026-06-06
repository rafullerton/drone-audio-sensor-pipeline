# AST voice-filter — long-running Container App (no ingress).
#
# Real Audio Spectrogram Transformer (AudioSet) voice detector. The model is
# baked into the image (downloaded at build) and loaded from the offline HF
# cache at runtime — no egress dependency. Forwards non-voice bursts to
# audio_bursts and drops voice bursts (XDEL + kind=voice Cosmos record).
FROM python:3.11-slim

WORKDIR /app

# torch needs libgomp (OpenMP); the slim base omits it, so `import torch` fails
# and transformers reports "PyTorch not found".
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# CPU-only torch + torchaudio first (the AST feature extractor uses torchaudio
# for filterbank features; the default wheels bundle CUDA and are multi-GB).
# torch >= 2.4 — current transformers disables PyTorch on older versions.
RUN pip install --no-cache-dir torch==2.4.1 torchaudio==2.4.1 --index-url https://download.pytorch.org/whl/cpu

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Bake the AST checkpoint into the image's HF cache (no runtime download).
ARG AST_MODEL=MIT/ast-finetuned-audioset-10-10-0.4593
RUN python -c "from transformers import ASTForAudioClassification, AutoFeatureExtractor; \
    AutoFeatureExtractor.from_pretrained('${AST_MODEL}'); \
    ASTForAudioClassification.from_pretrained('${AST_MODEL}')"

COPY src/ ./src/

ENV PYTHONPATH=/app/src
# Use the baked cache only; never reach huggingface.co at runtime.
ENV HF_HUB_OFFLINE=1
ENV TRANSFORMERS_OFFLINE=1
CMD ["python", "-m", "ast_filter.main"]
