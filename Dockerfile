FROM python:3.12-slim

WORKDIR /app

# The database must live on a volume. Compose mounts one at /data; VOLUME below makes a bare
# `docker run` keep it too, instead of writing it into the container layer and losing it on rm.
ENV PYTHONUNBUFFERED=1 \
    DB_PATH=/data/worlds.db

RUN mkdir -p /data
VOLUME ["/data"]

# Requirements first and alone: this layer caches until the pins actually change.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

EXPOSE 8000
# /login is behind BasicAuth (401 unauthenticated); /static/ is the exempt path, so probe that.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/static/style.css').status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
