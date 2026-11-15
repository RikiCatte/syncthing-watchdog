FROM python:3.13-alpine

ENV PYTHONUNBUFFERED=1

# zoneinfo needs the system tz database, which alpine does not ship by default
RUN apk add --no-cache tzdata \
    && addgroup -S app \
    && adduser -S -G app app

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY syncwatch/ ./syncwatch/

# With a named volume, Docker copies this ownership. For a bind mount, the host
# directory must be owned by the app uid/gid (see README).
RUN mkdir -p /data && chown -R app:app /data
VOLUME ["/data"]

USER app
EXPOSE 8099

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8099/healthz', timeout=4)"]

CMD ["python", "-m", "syncwatch.app"]
