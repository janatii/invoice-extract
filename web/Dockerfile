# Paperlift web: public site, accounts (plans + invoice counter) and the app UI.
# Talks to the extraction engine (../backend) over HTTP at BACKEND_URL.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    WEB_DATA_DIR=/data \
    PORT=8000 \
    FORWARDED_ALLOW_IPS=*

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY webapp ./webapp
COPY add_user.py .
COPY static ./static
RUN useradd --uid 1000 --create-home appuser && mkdir -p /data && chown -R appuser /data
USER appuser
VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health', timeout=4)"

CMD ["sh", "-c", "exec uvicorn webapp.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers"]
