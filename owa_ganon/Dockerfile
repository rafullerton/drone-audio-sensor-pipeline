# New GANON-based OWA detector (the "local_white" template drop, targeted to
# replace the YAMNet-based Thrifty on the OWA ring).
#
# Layers: the numerical core + the ganon_v4_pkg support modules (data_loader,
# template_bank(_io), template_matcher, detection_utils, flac_source) + the NEW
# CLI (ganon_cli_local_white + pipeline/detection_modes/runtime/spectrogram),
# template.json, and the local_white configs.
#
# Build (small context — this dir only):
#   az acr build -r droneaudioacrmchmr --image drone-audio-detector-owaganon:<tag> owa_ganon
#
# Entrypoint today is the batch CLI (builds + deployable as a Container Apps Job).
# The live streaming service (consume audio_bursts_owa -> GANON -> direct-publish
# detections, like Thrifty's detection_publisher) is the follow-on wiring step.
FROM python:3.11-slim
# OS CVE patches + libgomp for scipy/scikit numerical kernels.
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --upgrade pip wheel
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ganon_pkg/ ./ganon_pkg/
# The CLI uses bare module imports (from ganon_cli_pipeline import ...), so the
# package dir must be importable.
ENV PYTHONPATH=/app/ganon_pkg
ENV MPLBACKEND=Agg
# Build-time smoke: the new CLI + all its support-module imports must resolve, and
# the JSON template bundle must load. Fails the build early if the drop is broken.
RUN cd /app/ganon_pkg \
    && python -c "import ganon_cli_local_white, ganon_cli_pipeline, ganon_cli_runtime, ganon_cli_detection_modes, ganon_cli_spectrogram; print('local_white CLI imports OK')" \
    && python -c "import json; d=json.load(open('template.json')); print('template.json OK:', d['format'], 'keys=%d' % len(d['keys']))"
ENTRYPOINT ["python", "/app/ganon_pkg/ganon_cli_local_white.py"]
CMD ["--help"]
