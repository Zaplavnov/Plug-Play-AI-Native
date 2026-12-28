FROM python:3.12-slim
WORKDIR /srv/runtime
COPY pyproject.toml README.md ./
COPY pnp_runtime ./pnp_runtime
RUN pip install --no-cache-dir . && useradd -m -u 10001 runtime && mkdir -p /workspace && chown runtime /workspace
USER runtime
ENV PYTHONUNBUFFERED=1
EXPOSE 8717
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=5 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8717/openapi.json', timeout=2)" || exit 1
CMD ["pnp-serve", "--workspace", "/workspace", "--host", "0.0.0.0"]
