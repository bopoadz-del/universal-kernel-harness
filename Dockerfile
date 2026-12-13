# syntax=docker/dockerfile:1
# Reproducible two-stage build (see README, "Reproducible image"). The base image is pinned by digest, every pip
# install uses hash-locked files with --require-hashes (the package's own wheel is hashed in the builder), no bytecode
# is compiled into the image, and BuildKit clamps every file time to SOURCE_DATE_EPOCH:
#   docker buildx build --provenance=false --sbom=false --build-arg SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) \
#     --output type=docker,name=kharness,rewrite-timestamp=true .
# The builder stage holds setuptools and builds the wheel; the runtime stage gets only the runtime lock and that
# wheel, and pip itself is removed from it, so no build tool is left in the image that runs. Example data is copied
# in only with --build-arg EXAMPLE_DATA=include; by default the data directory is mounted at run time.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

FROM ${PYTHON_IMAGE} AS builder
ARG SOURCE_DATE_EPOCH=0
ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH}
WORKDIR /build
COPY requirements-build.lock ./
RUN pip install --no-compile --no-deps --require-hashes -r requirements-build.lock
COPY pyproject.toml README.md LICENSE ./
COPY kharness ./kharness
RUN pip wheel --no-deps --no-build-isolation --wheel-dir /build/dist . \
    && wheel="$(ls /build/dist/kharness-*.whl)" \
    && echo "kharness @ file://$wheel --hash=sha256:$(sha256sum "$wheel" | cut -d' ' -f1)" > /build/wheel.lock
COPY requirements.lock ./
# the runtime install, into its own prefix: only the runtime lock and the wheel built above, both hash-checked
RUN pip install --no-compile --no-deps --require-hashes --prefix=/install -r requirements.lock -r /build/wheel.lock
# Example data is not part of the runtime image by default: the service reads its data from a mounted volume.
# EXAMPLE_DATA=include (an explicit build argument; CI's image job sets it, because the deployed demo serves the
# BOQ example) stages example/ for the runtime image; the default, exclude, stages nothing.
ARG EXAMPLE_DATA=exclude
COPY example /build/example
RUN mkdir -p /build/data \
    && case "$EXAMPLE_DATA" in \
         include) cp -a /build/example /build/data/example ;; \
         exclude) ;; \
         *) echo "EXAMPLE_DATA must be include or exclude, not '$EXAMPLE_DATA'" >&2; exit 1 ;; \
       esac

FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    KHARNESS_CONFIG=/app/deploy/harness.json \
    KHARNESS_STATE_DIR=/var/lib/kharness \
    PORT=8080
# Debian security fixes published after the base digest was built (the image job's vulnerability scan fails on any
# fixable HIGH or CRITICAL one); apt's lists, logs and caches are removed so the layer holds only the packages
RUN apt-get update \
    && apt-get upgrade --yes --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* /var/log/apt /var/log/dpkg.log /var/log/alternatives.log \
       /var/cache/ldconfig/aux-cache /var/cache/debconf/*-old /var/lib/dpkg/*-old
# no build or packaging tool is needed to run the service: remove pip (and setuptools/wheel if the base has them)
RUN python -m pip uninstall --yes --no-input pip setuptools wheel && rm -rf /usr/local/bin/pip* /tmp/*
COPY --from=builder /install /usr/local
WORKDIR /app
COPY deploy ./deploy
# the example data staged by the builder: nothing unless the build set EXAMPLE_DATA=include
COPY --from=builder /build/data/ /app/
RUN mkdir -p /var/lib/kharness && chown 10001:10001 /var/lib/kharness
# a numeric, non-root user: no /etc/passwd change, so no build-date field in the image
USER 10001:10001
EXPOSE 8080
# liveness only: the process serves. Readiness (a usable model provider) is /api/ready.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/api/health')"]
CMD ["sh", "-c", "exec kharness serve --config \"$KHARNESS_CONFIG\" --host 0.0.0.0 --port \"$PORT\""]
