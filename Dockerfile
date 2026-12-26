FROM python:3.10-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MEDIA_HOST=0.0.0.0 \
    MEDIA_OUTPUT_DIR=/data/converted

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY media_service.py media_config.py ./
COPY web ./web

RUN mkdir -p /data/converted
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; p = os.getenv('MEDIA_PORT') or os.getenv('PORT') or '8000'; urllib.request.urlopen('http://127.0.0.1:%s/api/health' % p, timeout=4)" || exit 1

CMD ["python", "media_service.py"]
