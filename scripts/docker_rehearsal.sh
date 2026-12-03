#!/usr/bin/env bash
# scripts/docker_rehearsal.sh -- the real-container test of the Docker packaging.
#
# Builds the image and runs it on the box's EXISTING (rootful) Docker as close to the rootless target as that
# allows: --read-only, --user 10001:10001, --cap-drop ALL, --security-opt no-new-privileges, ONE named volume,
# a tmpfs /tmp, loopback high ports only. It then proves (each line printed PASS or the script stops FAIL):
#
#   1 the image: uid 10001, the code is not writable (also without --read-only), only /data and /tmp are;
#   2 setup mode starts, logs its URL / token / certificate fingerprint, the token page answers over HTTPS
#     with that certificate, the container's filesystem layer stays empty (`docker diff`), a restart keeps the
#     state (same setup certificate, same database file);
#   3 the wizard, driven to its end with the rehearsal's test hooks (loopback + fake DNS + a fake ACME process),
#     and the process exits with status 0;
#   4 normal mode: EAS and webmail on ONE port by Host, the certificate verified against the issued chain, SMTP
#     STARTTLS delivering into the Inbox, then a settings Apply: the server restarts ITSELF (no helper), the
#     restart policy brings it back and the marker says `ok`.
#
# What it can NOT prove (only a rootless host can): that the slirp4netns / pasta port driver preserves client
# addresses, that the host's low ports bind after the sysctl, subuid ownership of the named volume. See
# docs/install-docker.md, section 12.
#
# Everything it makes is named pyxdock-* and is removed at the end (also on failure). It never touches another
# container, network or volume, binds only 127.0.0.1 on the four ports below (checked free first), and never
# mounts the Docker socket.
#
#   scripts/docker_rehearsal.sh            # build and run
#   PYXDOCK_KEEP=1 scripts/docker_rehearsal.sh   # leave pyxdock-* in place for a look (remove them yourself)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
P=pyxdock
IMG="$P-img:rehearsal"
CT="$P-srv"
PROBE="$P-probe"
VOL="$P-data"
PORT_SETUP="${PYXDOCK_PORT_SETUP:-19445}"
PORT_HTTPS="${PYXDOCK_PORT_HTTPS:-19443}"
PORT_SMTP="${PYXDOCK_PORT_SMTP:-19025}"
FAKE_ACME_PORT=14000
WORK="$(mktemp -d /tmp/pyxdock-work-XXXXXX)"

PASSED=0
pass() { PASSED=$((PASSED + 1)); printf 'PASS  %s\n' "$*"; }
fail() { printf 'FAIL  %s\n' "$*" >&2; exit 1; }
step() { printf '\n== %s\n' "$*"; }

cleanup() {
  local code=$?
  if [[ "${PYXDOCK_KEEP:-0}" == 1 ]]; then
    echo "kept: container $CT, volume $VOL, image $IMG, $WORK (remove them yourself)"
    return
  fi
  docker rm -f "$CT" "$PROBE" >/dev/null 2>&1 || true
  docker volume rm "$VOL" >/dev/null 2>&1 || true
  docker rmi "$IMG" >/dev/null 2>&1 || true
  rm -rf "$WORK"
  if [[ $code -ne 0 ]]; then echo "FAILED (exit $code); pyxdock-* removed" >&2; fi
}
trap cleanup EXIT

# ---- the rules of the box ------------------------------------------------------------------------------------
for name in "$CT" "$PROBE"; do
  docker inspect "$name" >/dev/null 2>&1 && fail "$name exists already: not touching it"
done
docker volume inspect "$VOL" >/dev/null 2>&1 && fail "volume $VOL exists already: not touching it"
docker image inspect "$IMG" >/dev/null 2>&1 && fail "image $IMG exists already: not touching it"
for port in "$PORT_SETUP" "$PORT_HTTPS" "$PORT_SMTP"; do
  if (( port < 1024 )); then fail "port $port is privileged"; fi
  if ss -ltnH "sport = :$port" | grep -q .; then fail "port $port is in use"; fi
done

RUN_ARGS=(--read-only --user 10001:10001 --cap-drop ALL --security-opt no-new-privileges
          --tmpfs /tmp:size=64m,mode=1777 -v "$VOL:/data" --init)

# docker diff, minus what `--init` itself adds (docker puts its docker-init binary into /usr/sbin)
layer_changes() { docker diff "$1" | grep -vE '^C /usr(/sbin)?$|^A /usr/sbin/docker-init$' || true; }
wait_log() { # wait_log PATTERN SECONDS: until the container's log matches
  local pattern="$1" seconds="$2" i
  for ((i = 0; i < seconds * 2; i++)); do
    if docker logs "$CT" 2>&1 | grep -q -- "$pattern"; then return 0; fi
    sleep 0.5
  done
  docker logs "$CT" 2>&1 | tail -n 30 >&2
  fail "no '$pattern' in the log of $CT within ${seconds}s"
}
last_token() { docker logs "$CT" 2>&1 | sed -n 's/^ *Token: *\([A-Za-z0-9_-]*\).*/\1/p' | tail -n 1; }
last_fingerprint() { docker logs "$CT" 2>&1 | sed -n 's/.*SHA-256 \([0-9A-F:]\{95\}\).*/\1/p' | tail -n 1; }
tcp_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
wait_port() { local i; for ((i = 0; i < 120; i++)); do tcp_open "$1" && return 0; sleep 0.5; done; fail "nothing listens on 127.0.0.1:$1"; }
served_fingerprint() { # retried: a published port accepts (the proxy does) before the server behind it does
  local i out
  for ((i = 0; i < 60; i++)); do
    out="$(openssl s_client -connect "127.0.0.1:$1" </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256 2>/dev/null \
      | sed 's/^.*=//' | tr 'a-f' 'A-F')"
    if [[ -n "$out" ]]; then printf '%s\n' "$out"; return 0; fi
    sleep 1
  done
  return 1
}
token_count() { docker logs "$CT" 2>&1 | grep -c '^ *Token:' || true; }

# ---- build -------------------------------------------------------------------------------------------------------
step "build the image ($IMG)"
docker build -q -t "$IMG" "$REPO" >/dev/null || fail "docker build"
pass "the image builds (multi-stage, bases pinned by digest, uv sync --frozen --no-dev)"

# ---- 1. the image ------------------------------------------------------------------------------------------------
step "1. the image: user, read-only code, writable places"
docker volume create "$VOL" >/dev/null
out="$(docker run --rm "${RUN_ARGS[@]}" --entrypoint sh "$IMG" -c '
  echo "uid=$(id -u)"
  touch /app/x 2>/dev/null && echo "app-writable=yes" || echo "app-writable=no"
  touch /app/.venv/lib/python3.12/site-packages/x 2>/dev/null && echo "site-writable=yes" || echo "site-writable=no"
  touch /etc/x 2>/dev/null && echo "etc-writable=yes" || echo "etc-writable=no"
  touch /usr/local/bin/x 2>/dev/null && echo "bin-writable=yes" || echo "bin-writable=no"
  touch /tmp/x 2>/dev/null && echo "tmp-writable=yes" || echo "tmp-writable=no"
  touch /data/x 2>/dev/null && echo "data-writable=yes" && rm /data/x || echo "data-writable=no"
  echo "writable-code-files=$(find /app ! -type l -writable 2>/dev/null | wc -l)"')"
grep -qx 'uid=10001' <<<"$out" || fail "not uid 10001: $out"
pass "the process runs as uid 10001, not 0"
grep -qx 'app-writable=no' <<<"$out" && grep -qx 'site-writable=no' <<<"$out" && grep -qx 'writable-code-files=0' <<<"$out" \
  || fail "the code is writable: $out"
pass "a non-root process cannot write /app or the virtualenv (find -writable lists nothing)"
grep -qx 'etc-writable=no' <<<"$out" && grep -qx 'bin-writable=no' <<<"$out" || fail "system paths writable: $out"
grep -qx 'tmp-writable=yes' <<<"$out" && grep -qx 'data-writable=yes' <<<"$out" || fail "/tmp or /data not writable: $out"
pass "with --read-only only /tmp (tmpfs) and /data (the volume) are writable"
out="$(docker run --rm --user 10001:10001 --cap-drop ALL --entrypoint sh "$IMG" -c \
  'touch /app/x 2>/dev/null && echo yes || echo no; touch /app/.venv/lib/python3.12/site-packages/x 2>/dev/null && echo yes || echo no')"
[[ "$out" == $'no\nno' ]] || fail "the code is writable even before --read-only: $out"
pass "the code is not writable even WITHOUT --read-only (root-owned files, not the flag, are the guard)"
missing="$(docker run --rm "${RUN_ARGS[@]}" "$IMG" python -I -c '
import importlib, pkgutil, pyexchangeserver
bad = []
for mod in pkgutil.walk_packages(pyexchangeserver.__path__, "pyexchangeserver."):
    try:
        importlib.import_module(mod.name)
    except Exception as exc:  # a dependency the --no-dev environment lacks
        bad.append(f"{mod.name}: {type(exc).__name__}: {exc}")
print("\n".join(bad))')"
[[ -z "$missing" ]] || fail "modules that do not import in the --no-dev environment: $missing"
pass "every module of the package imports in the --no-dev environment (no dependency only the dev group had)"
[[ "$(docker run --rm --entrypoint sh "$IMG" -c 'grep -c . /proc/self/status >/dev/null; id -u')" == 10001 ]] \
  || fail "the image's default user is not 10001"
pass "the image's default user is 10001 (USER in the Dockerfile)"

# ---- 2. setup mode, production-like -------------------------------------------------------------------------------
step "2. setup mode (production-like: loopback high port published)"
docker run -d --name "$CT" "${RUN_ARGS[@]}" -p "127.0.0.1:$PORT_SETUP:8445" "$IMG" >/dev/null
wait_log 'Token:' 90
token="$(last_token)"; announced="$(last_fingerprint)"
[[ -n "$token" && ${#announced} -eq 95 ]] || fail "no token or fingerprint in the log"
pass "setup mode started and logged its URL, token and certificate fingerprint"
wait_port "$PORT_SETUP"
page="$(curl -sk --max-time 20 "https://127.0.0.1:$PORT_SETUP/")"
grep -q 'name="token"' <<<"$page" || fail "the token page did not answer: ${page:0:300}"
[[ "$(served_fingerprint "$PORT_SETUP")" == "$announced" ]] || fail "the served certificate is not the announced one"
pass "the token page answers over HTTPS with exactly the announced certificate"
denied="$(curl -sk --max-time 20 "https://127.0.0.1:$PORT_SETUP/step/domain")"
grep -q 'name="token"' <<<"$denied" || fail "a step page answered without a token"
pass "without the token every step page is the token page"
docker exec "$CT" python -I /app/healthcheck.py || fail "the healthcheck failed in setup mode"
pass "the HEALTHCHECK script succeeds in setup mode (setup port accepts)"
[[ "$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}} {{.Config.User}}' "$CT")" == 'true 10001:10001' ]] || fail "read-only/user not as asked"
[[ -z "$(layer_changes "$CT")" ]] || fail "the container wrote into its filesystem layer: $(layer_changes "$CT")"
pass "docker diff is empty: nothing was written to the container's own filesystem (only /data and /tmp can be)"
uids="$(docker top "$CT" -eo pid,uid | tail -n +2 | awk '{print $2}' | sort -u)"
[[ "$uids" == 10001 ]] || fail "a process in the container is not uid 10001: $uids"
pass "every process in the container (docker-init included) runs as uid 10001"
if docker logs "$CT" 2>&1 | grep -qiE 'read-only file system|permission denied|Traceback'; then
  docker logs "$CT" 2>&1 | grep -iE 'read-only file system|permission denied|Traceback' >&2; fail "an error in the log"
fi
pass "the log has no read-only, permission or traceback errors"
listing="$(docker exec "$CT" find /data -maxdepth 3 -printf '%U:%G %m %p\n' | sort -k3)"
printf '%s\n' "$listing" | sed 's/^/      /'
grep -q ' /data/pyexchange.db$' <<<"$listing" && grep -q ' /data/state/setup' <<<"$listing" \
  || fail "the database or the setup state is not under /data"
if grep -v '^10001:10001 ' <<<"$listing" | grep -q .; then fail "a file in /data is not owned by 10001"; fi
pass "the database and the setup state are under /data, all owned by 10001"
before="$(docker exec "$CT" sha256sum /data/state/setup/setup-cert.pem | cut -d' ' -f1)"
seen="$(token_count)"
docker restart "$CT" >/dev/null
for _ in $(seq 1 180); do [[ "$(token_count)" -gt "$seen" ]] && break; sleep 0.5; done
[[ "$(token_count)" -gt "$seen" ]] || fail "no new token after the restart"
after="$(docker exec "$CT" sha256sum /data/state/setup/setup-cert.pem | cut -d' ' -f1)"
[[ "$before" == "$after" ]] || fail "the setup certificate changed over a restart"
[[ "$(served_fingerprint "$PORT_SETUP")" == "$announced" ]] || fail "the fingerprint changed over a restart"
[[ "$(last_token)" != "$token" ]] || fail "the token did not change over a restart"
docker exec "$CT" test -s /data/pyexchange.db || fail "the database is gone after a restart"
pass "a restart keeps the state (same setup certificate and fingerprint, database present) and issues a new token"
for _ in $(seq 1 80); do
  health="$(docker inspect -f '{{.State.Health.Status}}' "$CT")"
  [[ "$health" == healthy ]] && break
  sleep 2
done
[[ "$health" == healthy ]] || fail "docker's own health status is '$health'"
pass "docker's HEALTHCHECK reports healthy"
docker rm -f "$CT" >/dev/null

# ---- 3. the wizard to its end, with the rehearsal's test hooks --------------------------------------------------------
step "3. the wizard, driven to its end (test hooks: loopback, fake DNS, fake ACME)"
docker run --rm --name "$PROBE" --user 10001:10001 --cap-drop ALL --read-only -v "$VOL:/data" --entrypoint sh "$IMG" -c \
  "printf '%s' '{\"acme_directory\": \"http://127.0.0.1:$FAKE_ACME_PORT/directory\", \"dns\": {}}' > /data/hooks.json"
docker run -d --name "$CT" "${RUN_ARGS[@]}" \
  -e PYEXCHANGE_WEB_DEV=1 -e PYEXCHANGE_SETUP_TEST_HOOKS=/data/hooks.json \
  -e PYEXCHANGE_HTTP_HOST=127.0.0.1 -e PYEXCHANGE_SMTP_HOST=127.0.0.1 -e PYEXCHANGE_MSA_HOST=127.0.0.1 \
  "$IMG" >/dev/null
wait_log 'TEST HOOKS ON' 90
wait_log 'Token:' 30
token="$(last_token)"
mkdir -p "$WORK/stage/adminops" "$WORK/stage/rehearsal"
cp "$REPO/tests/adminops/fake_acme.py" "$WORK/stage/adminops/"
cp "$REPO/tests/rehearsal/fake_acme_process.py" "$WORK/stage/rehearsal/"
docker exec "$CT" mkdir -p /tmp/rh
tar -C "$WORK/stage" -cf - . | docker exec -i "$CT" tar -C /tmp/rh -xf -
docker exec -d "$CT" python -I /tmp/rh/rehearsal/fake_acme_process.py "$FAKE_ACME_PORT" http://127.0.0.1:8080 /tmp/rh/ca.pem
for _ in $(seq 1 60); do docker exec "$CT" test -s /tmp/rh/ca.pem 2>/dev/null && break; sleep 0.5; done
docker exec "$CT" cat /tmp/rh/ca.pem > "$WORK/ca.pem"
[[ -s "$WORK/ca.pem" ]] || fail "the fake ACME process did not start"
result="$(docker exec -i "$CT" python -I - wizard "$token" 8445 < "$REPO/scripts/docker_rehearsal_driver.py" | tee /dev/stderr | sed -n 's/^RESULT //p')"
[[ -n "$result" ]] || fail "the wizard driver gave no result"
secret="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["secret"])' "$result")"
pass "the wizard ran from the token to Finish inside the read-only container"
code="$(timeout 60 docker wait "$CT")"
[[ "$code" == 0 ]] || { docker logs "$CT" 2>&1 | tail -n 20 >&2; fail "the process exited with $code, not 0"; }
docker logs "$CT" 2>&1 | grep -q 'setup: finished' || fail "no 'setup: finished' in the log"
pass "Finish ended the process with exit status 0 (the restart policy then starts normal mode)"
docker rm "$CT" >/dev/null
docker run --rm --name "$PROBE" --user 10001:10001 --cap-drop ALL --read-only -v "$VOL:/data" --entrypoint sh "$IMG" -c \
  'rm -f /data/hooks.json; ls /data/state/tls /data/dkim' | sed 's/^/      /'
pass "the certificate chain and the DKIM key are under /data/state/tls and /data/dkim"

# ---- 4. normal mode ------------------------------------------------------------------------------------------------
step "4. normal mode (restart policy unless-stopped, as compose.yaml sets it)"
docker run -d --name "$CT" --restart unless-stopped "${RUN_ARGS[@]}" \
  -p "127.0.0.1:$PORT_HTTPS:8443" -p "127.0.0.1:$PORT_SMTP:2525" "$IMG" >/dev/null
wait_log 'direct mode: https' 90
wait_port "$PORT_HTTPS"; wait_port "$PORT_SMTP"
if docker exec "$CT" python -I -c 'import socket,sys; sys.exit(0 if socket.socket().connect_ex(("127.0.0.1", 8445)) == 0 else 1)'; then
  fail "the setup port is still open in normal mode"
fi
pass "normal mode started on the same volume; the setup port stays closed"
for _ in $(seq 1 30); do docker exec "$CT" python -I /app/healthcheck.py && break; sleep 1; done
docker exec "$CT" python -I /app/healthcheck.py || fail "the healthcheck failed in normal mode"
pass "the HEALTHCHECK script succeeds in normal mode (SMTP greets with 220)"
(cd "$REPO" && uv run python scripts/docker_rehearsal_driver.py normal "$PORT_HTTPS" "$PORT_SMTP" "$WORK/ca.pem" "$secret" --apply) \
  || fail "the normal-mode driver failed"
pass "EAS and webmail on one port by Host, verified chain, SMTP into the Inbox, admin elevation"
restarts=0
for _ in $(seq 1 120); do
  restarts="$(docker inspect -f '{{.RestartCount}}' "$CT")"
  marker="$(docker exec "$CT" cat /data/state/restart-marker.json 2>/dev/null || true)"
  if [[ "$restarts" -ge 1 && "$marker" == *'"state": "ok"'* ]]; then break; fi
  sleep 1
done
[[ "$restarts" -ge 1 ]] || fail "the container never restarted after Apply"
[[ "$marker" == *'"state": "ok"'* ]] || fail "the restart marker is not ok: $marker"
printf '      marker: %s\n' "$marker"
pass "Apply: the server exited cleanly, the restart policy brought it back, the marker is 'ok' (no helper involved)"
wait_port "$PORT_HTTPS"
[[ -z "$(layer_changes "$CT")" ]] || fail "the container wrote into its filesystem layer: $(layer_changes "$CT")"
pass "docker diff is still empty after normal mode and a self-restart"
uids="$(docker top "$CT" -eo pid,uid | tail -n +2 | awk '{print $2}' | sort -u)"
[[ "$uids" == 10001 ]] || fail "a process is not uid 10001: $uids"
pass "still only uid 10001"
docker exec "$CT" sh -c 'touch /app/x' 2>/dev/null && fail "the running container can write /app" || true
pass "the running container cannot write /app"

step "all $PASSED checks passed"
