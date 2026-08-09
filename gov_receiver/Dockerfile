# Gov dual-path receiver (SAS/blob vs direct/Redis A/B latency harness).
# HTTP ingress = the DIRECT path (POST /gov/upload); a background thread polls the
# gov blob for the SAS path. Both XADD 5s FLAC bursts to the audio_bursts stream.
FROM python:3.11-slim
# soundfile needs libsndfile; patch base for OS CVEs.
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends libsndfile1 \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --upgrade pip wheel
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# BOTH modules — omitting geo_site.py cost the first 19 real packets (2026-07-08:
# owa-geo-v2 shipped without it; every zip crashed at routing and was consumed).
COPY receiver.py geo_site.py source_contract.py ./
ENV RECV_HTTP_PORT=8099
EXPOSE 8099
CMD ["python", "receiver.py"]
