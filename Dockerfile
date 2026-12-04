FROM python:3.12-alpine

LABEL org.opencontainers.image.title="CS2 Server Console" \
      org.opencontainers.image.description="Web console, RCON, maps, plugins and metrics for a Counter-Strike 2 dedicated server" \
      org.opencontainers.image.licenses="MIT"

WORKDIR /app
COPY app.py index.html ./

ARG APP_VERSION=dev
ARG APP_BUILD=
ENV APP_VERSION=$APP_VERSION \
    APP_BUILD=$APP_BUILD

ENV DATA_DIR=/data \
    CSGO_DIR=/csgo \
    PORT=8088 \
    BIND=0.0.0.0

VOLUME ["/data"]
EXPOSE 8088

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8088/healthz',timeout=2)" || exit 1

CMD ["python3", "app.py"]
