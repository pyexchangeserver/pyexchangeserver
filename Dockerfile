# syntax=docker/dockerfile:1
#
# The server as an image for a rootless Docker host (docs/install-docker.md).
#
# What the image keeps, so that nothing running as root ever runs code the server can write:
#   1. the code and its virtualenv are BAKED IN (built here, never a bind-mounted checkout);
#   2. the server runs as the fixed non-root uid 10001 and cannot write one byte of /app: every
#      file there is owned by root and not writable by anyone else, so the image runs with
#      `--read-only` (plus a tmpfs on /tmp);
#   3. nothing on the host runs as root from a path the container can write (the ops jobs in this
#      image, /app/ops, run in the `monitor` compose profile as the same non-root uid, never as root);
#   4. the Docker socket is never mounted (compose.yaml has no such line).
#
# ALL state is under ONE volume mounted at /data: the database and its -wal / -shm, the DKIM keys, the
# ACME account and certificates, the setup state and the restart marker. The container's ports are all
# unprivileged; the host publishes 25 / 587 / 465 / 443 / 80 onto them (compose.yaml).
#
# Every base is pinned by digest (bump them on purpose: `docker pull`, then copy the new digest).

FROM ghcr.io/astral-sh/uv:0.11.21@sha256:ff07b86af50d4d9391d9daf4ff89ce427bc544f9aae87057e69a1cc0aa369946 AS uv

# The Litestream image compose.yaml runs: the monitor's and the restore drill's binary is the
# replicator's own.
FROM litestream/litestream:0.5.17@sha256:4b02b9859a6b6b4087d8b8944e15f7e984bd7957cba322bbeee38b0e27b9656a AS litestream

FROM python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df AS build
COPY --from=uv /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python
WORKDIR /app
# the dependencies first (a layer that only changes with uv.lock) ...
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
# ... then the project itself, installed INTO the venv (not editable: /app/src is not needed to run)
COPY src ./src
COPY migrations ./migrations
COPY alembic.ini ./
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df AS runtime
# The runtime user: a fixed uid, no login, no home. /data is the one volume; it is made here, owned by
# that uid, so a NEW named volume copies this ownership (a bind mount needs `chown 10001` on the host,
# or the rootless user-namespace equivalent: docs/install-docker.md).
RUN groupadd --system --gid 10001 pyx \
 && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin pyx \
 && install -d -o 10001 -g 10001 -m 0700 /data
# Root-owned, and not group- or world-writable (COPY keeps the build stage's modes: umask 022).
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/migrations /app/migrations
COPY --from=build /app/alembic.ini /app/alembic.ini
COPY deployment/docker/healthcheck.py /app/healthcheck.py
# The ops tools of the `monitor` profile (python -m pyxops.scheduler): standard library only; the config
# bundle's S3 client is left out, a Docker install has no bundle.
COPY deployment/ops/pyxops /app/ops/pyxops
RUN chmod -R go-w /app && chown -R root:root /app
COPY --from=litestream /usr/local/bin/litestream /usr/local/bin/litestream

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONPATH=/app/ops \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    PYEXCHANGE_DEPLOYMENT=docker \
    PYEXCHANGE_MIGRATIONS_DIR=/app/migrations \
    PYEXCHANGE_DATABASE_URL=sqlite+pysqlite:////data/pyexchange.db \
    PYEXCHANGE_STATE_DIR=/data/state \
    PYEXCHANGE_DKIM_DIR=/data/dkim \
    PYEXCHANGE_SETUP_PORT=8445 \
    PYEXCHANGE_SMTP_PORT=2525 \
    PYEXCHANGE_MSA_SUBMISSION_PORT=2587 \
    PYEXCHANGE_MSA_SMTPS_PORT=2465 \
    PYEXCHANGE_HTTP_PORT=8444 \
    PYEXCHANGE_DIRECT_HTTPS_PORT=8443 \
    PYEXCHANGE_DIRECT_HTTP_PORT=8080

# Container ports (the host publishes 25, 587, 465, 443 and 80 onto these; see compose.yaml).
EXPOSE 2525 2587 2465 8443 8080 8445
VOLUME /data
WORKDIR /data
USER 10001:10001

# Healthy while the SMTP port answers (normal mode) or the setup port accepts (setup mode).
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-I", "/app/healthcheck.py"]

STOPSIGNAL SIGTERM
CMD ["pyexchange"]
