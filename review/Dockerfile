# Review plane (QST analog): live spectrogram + signatures + detection map.
# Local default reads the Redis detections stream + in-memory signatures; set
# REVIEW_DETECTIONS_SOURCE=cosmos + REVIEW_SIGNATURES_SOURCE=cosmos for prod
# (add azure-cosmos/azure-identity to requirements).
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
ENV PYTHONPATH=/app/src
ENV REVIEW_HOST=0.0.0.0
ENV REVIEW_PORT=8080
EXPOSE 8080
CMD ["python", "-m", "review.main"]
