#!/usr/bin/env bash
# The whole suite as it runs before a deploy, with the coverage figure docs/testing.md records.
#
#   scripts/full_suite.sh [OUT_DIR] [extra pytest args...]
#
# Writes OUT_DIR (default: ./.full-suite/<UTC time>-<short sha>): pytest.log, junit.xml (per-test times),
# coverage.json + coverage.txt (line coverage of src/pyexchangeserver), commit. Includes the first-run
# rehearsal (PYX_REHEARSAL=1). Run it from a worktree, never from the live checkout (it is the server's
# code), and alone: on a small box it is capped so that a runaway test cannot take the session down.
set -euo pipefail
cd "$(dirname "$0")/.."
sha=$(git rev-parse --short HEAD)
out=${1:-.full-suite/$(date -u +%Y%m%dT%H%M%SZ)-$sha}
shift || true
mkdir -p "$out"
git rev-parse HEAD > "$out/commit"
git status --porcelain > "$out/dirty"   # empty when the figure belongs to the commit alone

run=(env PYX_REHEARSAL=1 COVERAGE_CORE=sysmon COVERAGE_FILE="$out/.coverage"
     uv run pytest -q -rfEX -p no:cacheprovider --cov --cov-report=
     --junitxml="$out/junit.xml" -o junit_family=xunit2 "$@")
if command -v systemd-run >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
    run=(systemd-run --user --scope --quiet -p MemoryMax=4G -p MemorySwapMax=2G -- "${run[@]}")
fi
status=0
"${run[@]}" > "$out/pytest.log" 2>&1 || status=$?
COVERAGE_FILE="$out/.coverage" uv run coverage json -q -o "$out/coverage.json" || true
COVERAGE_FILE="$out/.coverage" uv run coverage report --skip-covered --sort=cover > "$out/coverage.txt" || true
tail -n 3 "$out/pytest.log"
grep -E '^TOTAL' "$out/coverage.txt" || true
echo "results in $out (pytest exit $status)"
exit "$status"
