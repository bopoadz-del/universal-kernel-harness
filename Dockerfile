FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 KHARNESS_CONFIG=/app/deploy/harness.json PORT=8080
COPY pyproject.toml README.md ./
COPY kharness ./kharness
RUN pip install --no-cache-dir .
COPY deploy ./deploy
COPY example ./example
RUN useradd -m -u 10001 kh && chown -R kh /app
USER kh
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/api/health')"
CMD ["sh", "-c", "kharness serve --config \"$KHARNESS_CONFIG\" --host 0.0.0.0 --port \"$PORT\""]
