# Ganon v4 validator (stage 2). Mock-capable base image; for real Ganon install
# the argos-ganon CLI + its deps and set VALIDATOR_GANON_CMD.
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
ENV PYTHONPATH=/app/src
CMD ["python", "-m", "validator.main"]
