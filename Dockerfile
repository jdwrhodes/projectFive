FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PROJECTFIVE_HOST=0.0.0.0 \
    PROJECTFIVE_PORT=8000 \
    PROJECTFIVE_DB_PATH=/data/monitors.db

COPY app.py ./
COPY static ./static

RUN pip install --no-cache-dir fastapi "uvicorn[standard]" httpx \
    && mkdir -p /data

EXPOSE 8000

CMD ["python", "app.py"]
