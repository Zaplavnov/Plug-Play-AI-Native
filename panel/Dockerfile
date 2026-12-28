FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_LINK_MODE=copy
RUN apt-get update && apt-get install -y --no-install-recommends \
      git nodejs npm docker.io docker-compose-v2 docker-buildx ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv
WORKDIR /app
COPY runtime /app/runtime
COPY panel /app/panel
COPY integration /app/integration
COPY sdk /app/sdk
RUN pip install --no-cache-dir /app/runtime /app/panel
RUN useradd --create-home --uid 10001 panel && mkdir -p /workspace && chown -R panel:panel /workspace
USER panel
EXPOSE 8720
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=5 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8720/', timeout=2)" || exit 1
CMD ["pnp-panel", "--workspace", "/workspace", "--host", "0.0.0.0", "--port", "8720"]
