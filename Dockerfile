# syntax=docker/dockerfile:1
# Reproducible build (see README, "Reproducible image"): the base image is pinned by digest, every Python
# dependency is installed from hash-locked files, no bytecode is compiled into the image, no user database is
# written, and BuildKit clamps every file time to SOURCE_DATE_EPOCH:
#   docker buildx build --build-arg SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) \
#     --output type=docker,name=kharness,rewrite-timestamp=true .
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM ${PYTHON_IMAGE}
ARG SOURCE_DATE_EPOCH=0
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    KHARNESS_CONFIG=/app/deploy/harness.json \
    KHARNESS_STATE_DIR=/var/lib/kharness \
    PORT=8080
WORKDIR /app
COPY requirements.lock requirements-build.lock ./
RUN pip install --no-compile --no-deps --require-hashes -r requirements.lock -r requirements-build.lock
COPY pyproject.toml README.md LICENSE ./
COPY kharness ./kharness
RUN pip install --no-compile --no-deps --no-build-isolation . \
    && rm -rf build kharness.egg-info /tmp/* \
    && mkdir -p /var/lib/kharness \
    && chown 10001:10001 /var/lib/kharness
COPY deploy ./deploy
COPY example ./example
# a numeric user: no /etc/passwd change, so no build-date field in the image
USER 10001:10001
EXPOSE 8080
# liveness only: the process serves. Readiness (a usable model provider) is /api/ready.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/api/health')"]
CMD ["sh", "-c", "exec kharness serve --config \"$KHARNESS_CONFIG\" --host 0.0.0.0 --port \"$PORT\""]
