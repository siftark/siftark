FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1
RUN apt-get update && apt-get install -y --no-install-recommends git make ffmpeg nodejs && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir uv==0.13.12
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project
RUN --mount=type=bind,source=README.md,target=/app/README.md \
    --mount=type=bind,source=src,target=/app/src \
    uv sync --locked

RUN useradd --create-home gate && chown gate:gate /app && \
    install -d -m 700 -o gate -g gate /home/gate/.secrets && \
    install -m 600 -o gate -g gate /dev/null /home/gate/.secrets/gate-sentinel && \
    mkdir -p /private && ln -s /tmp /private/tmp
USER gate
ENV UV_OFFLINE=1 UV_NO_SYNC=1
