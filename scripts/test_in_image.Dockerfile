# The test runner of scripts/test_in_image.sh: the Dockerfile's runtime base image (its CPython and
# SQLite) plus uv, git, Debian's python3 (a host's /usr/bin/python3, which install.sh checks for),
# systemd (systemd-analyze, which the unit-file tests verify the units with) and Node.js (which the
# tests of the web pages run the shipped scripts with).
# BASE and UV are the image references the script reads from the Dockerfile.
ARG BASE
ARG UV
FROM ${UV} AS uv
FROM ${BASE}
COPY --from=uv /uv /uvx /bin/
RUN apt-get update && apt-get install -y --no-install-recommends git nodejs python3 systemd \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'
ENV UV_PYTHON=/usr/local/bin/python UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/src/.venv UV_CACHE_DIR=/uvcache PYTHONDONTWRITEBYTECODE=1
