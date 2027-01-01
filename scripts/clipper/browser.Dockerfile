# Appended to gate-offline.Dockerfile. No developer credentials or browser profile.
USER root
RUN apt-get update && apt-get install -y --no-install-recommends chromium chromium-driver fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir selenium==4.35.0
USER gate
