# syntax=docker/dockerfile:1
# Built from the pack folder alone (scripts/build_store_pack.py fills in the wheel and the lock):
#   docker build -t kernel-harness block_store/packs/kernel_harness
# The base image is pinned by digest and every package by hash.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    KHARNESS_HOME=/var/lib/kharness \
    PORT=8080
RUN apt-get update \
    && apt-get upgrade --yes --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.lock wheel.lock *.whl /build/
RUN pip install --no-cache-dir --no-compile --no-deps --require-hashes -r /build/requirements.lock -r /build/wheel.lock \
    && python -m pip uninstall --yes --no-input pip \
    && rm -rf /build
COPY scripts ./scripts
RUN mkdir -p /var/lib/kharness && chown 10001:10001 /var/lib/kharness
USER 10001:10001
# an image that cannot start an empty company is not built
RUN python scripts/release_gate.py
VOLUME /var/lib/kharness
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/api/health')"]
ENTRYPOINT ["sh", "/app/scripts/entrypoint.sh"]
