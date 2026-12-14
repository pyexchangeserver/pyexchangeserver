#!/usr/bin/env bash
# Run a command in this checkout on the Python the server ships on.
#
#   scripts/test_in_image.sh [command...]       # default: scripts/full_suite.sh
#   scripts/test_in_image.sh uv run pytest -q tests/store/test_admin.py
#
# The command runs in the base image of the Dockerfile's runtime stage (CPython and Debian's SQLite,
# the ones production runs) with uv (the version the Dockerfile copies) and git added. The checkout
# is mounted at /src; the virtualenv and uv's cache live in Docker volumes, never in the checkout.
# The virtualenv's volume is mounted over /src/.venv, where the ops tests look for the deployed
# commands as on a systemd install (<checkout>/.venv/bin/pyexchange-admin); a .venv of the host's
# own stays as it is, hidden from the container (Docker makes an empty .venv where there is none).
# Memory is capped (PYX_TEST_MEMORY, a whole number of GiB with a g, default 4g; swap 2g more).
# Needs Docker. Run it from a worktree, not from the live checkout.
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
tag=pyx-test-base:local
volume_suffix=$(printf '%s' "$root" | cksum | cut -d' ' -f1)
memory=${PYX_TEST_MEMORY:-4g}

# The image is rebuilt (a no-op when its layers are cached) so that it follows the Dockerfile's pins.
docker build -q -t "$tag" \
  --build-arg "BASE=$(sed -n 's/^FROM \(\S*\) AS runtime$/\1/p' "$root/Dockerfile")" \
  --build-arg "UV=$(sed -n 's/^FROM \(\S*\) AS uv$/\1/p' "$root/Dockerfile")" \
  - < "$root/scripts/test_in_image.Dockerfile" >/dev/null

if [ "$#" -eq 0 ]; then
  set -- scripts/full_suite.sh
fi

# A worktree's .git file names a directory outside it: mount that one at the same path so git works.
git_mount=()
common=$(git -C "$root" rev-parse --path-format=absolute --git-common-dir)
if [ "$common" != "$root/.git" ]; then
  git_mount=(-v "$common:$common")
fi

exec docker run --rm --init --memory "$memory" --memory-swap "$(( ${memory%g} + 2 ))g" \
  -v "$root":/src "${git_mount[@]}" -v "pyx-test-dotvenv-$volume_suffix":/src/.venv -v pyx-test-uv-cache:/uvcache \
  -w /src -e PYX_REHEARSAL -e COVERAGE_CORE -e COVERAGE_FILE \
  "$tag" bash -c 'cd /src && uv sync --frozen -q && exec "$@"' bash "$@"
