FROM python:3.11-slim
# Security: pull the latest patched base packages (OS-level CVEs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/*
# Security: patch build tooling (clears pip/wheel/jaraco.context language CVEs).
RUN pip install --no-cache-dir --upgrade pip wheel jaraco.context
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
ENV PYTHONPATH=/app/src
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "tier_sync.main"]
