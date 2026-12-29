FROM python:3.13-alpine

ARG BUILD_VERSION="dev"
ARG BUILD_ARCH="amd64"

RUN pip install --no-cache-dir "aiohttp>=3.11,<4"

COPY app /app
WORKDIR /app
ENV PYTHONUNBUFFERED=1

CMD ["python3", "-m", "agent"]

LABEL io.hass.type="app" io.hass.version="${BUILD_VERSION}" io.hass.arch="${BUILD_ARCH}"
