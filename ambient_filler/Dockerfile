# Ambient-temperature filler — hourly Container Apps Job.
# Reads sensors:soh from Redis, fetches Open-Meteo 2 m air temp per location,
# writes per-sensor + per-site ambient docs to Cosmos `ambient_history` for the
# SOH graph's Δ-above-ambient history. Runs once and exits (cron 0 * * * *).
FROM python:3.11-slim
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --upgrade pip
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ambient_filler.py site_norm.py ./
CMD ["python", "ambient_filler.py"]
