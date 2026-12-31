FROM python:3.13-alpine

ARG BUILD_VERSION="dev"
ARG BUILD_ARCH="amd64"

RUN pip install --no-cache-dir "aiohttp>=3.11,<4"

COPY app /app
WORKDIR /app
ENV PYTHONUNBUFFERED=1

# Supervisor restarts the app when this fails and its watchdog is on.
HEALTHCHECK --start-period=30s --start-interval=2s --interval=60s --timeout=10s \
  CMD wget -q -O /dev/null http://127.0.0.1:8099/health

CMD ["python3", "-m", "agent"]

LABEL io.hass.type="app" io.hass.version="${BUILD_VERSION}" io.hass.arch="${BUILD_ARCH}"
