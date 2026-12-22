# The assistant runtime as a container: mount a directory with pnp.yaml and the approved package at /config.
FROM python:3.12-slim
WORKDIR /srv/runtime
COPY pyproject.toml README.md ./
COPY pnp_runtime ./pnp_runtime
RUN pip install --no-cache-dir . && useradd -m -u 10001 runtime && mkdir -p /data && chown runtime /data
USER runtime
ENV PYTHONUNBUFFERED=1
EXPOSE 8717
CMD ["pnp-serve", "/config/pnp.yaml"]
