# Angels Envy detector (stage 1). Mock-capable base image; for the real YAMNet
# head add `tensorflow tensorflow-hub` to requirements and mount the model.
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./src/
ENV PYTHONPATH=/app/src
CMD ["python", "-m", "detector.main"]
