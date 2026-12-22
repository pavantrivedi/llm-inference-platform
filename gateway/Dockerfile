FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Pick up OS security fixes published since the base image was built.
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt \
 && pip uninstall -y pip setuptools wheel || true

COPY app ./app

USER 10001:10001
EXPOSE 8080

# No curl and no HEALTHCHECK: Kubernetes probes hit /healthz and /readyz over HTTP.
# The slim base image still ships a shell (sh, bash); the chart runs the container
# as non-root with a read-only root filesystem and no Linux capabilities.
ENTRYPOINT ["python", "-m", "uvicorn", "--factory", "app.main:build_app", \
            "--host", "0.0.0.0", "--port", "8080", "--no-access-log", "--proxy-headers"]
