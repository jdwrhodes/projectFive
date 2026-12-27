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

# Probe /health with the container's own Python: python:3.12-slim ships no
# curl/wget, and urllib is stdlib, so no dependency is added. PROJECTFIVE_PORT
# is read at probe time (default 8000); a non-200 response, a refused
# connection, or a timeout exits non-zero and marks the container unhealthy.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,sys,urllib.request as u; sys.exit(0 if u.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PROJECTFIVE_PORT', '8000'), timeout=4).status == 200 else 1)"

CMD ["python", "app.py"]
