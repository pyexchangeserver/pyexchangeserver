#!/usr/bin/env bash
# Run rspamd (content spam scoring) + a private Redis (Bayes / learning state) + a private recursive
# resolver (unbound, for DNS blocklists) for pyexchangeserver.
#
# The mail server calls rspamd's HTTP API before delivering internet mail
# (PYEXCHANGE_RSPAMD_URL, normal worker :11333) and teaches it on Junk moves (controller :11334,
# PYEXCHANGE_RSPAMD_PASSWORD). Both ports are published on 127.0.0.1 ONLY — the server runs on the
# host; nothing outside the box can reach rspamd. Redis and unbound are not published at all
# (private docker network).
#
# Idempotent: re-running recreates the containers with the same config, volumes and password.
# The controller password is generated once into $SECRET (0600, root) and never printed; the env
# file line PYEXCHANGE_RSPAMD_PASSWORD must hold the same value (the script only reminds you when
# the env file lacks it — copy the value from $SECRET).
set -euo pipefail

RSPAMD_IMAGE="rspamd/rspamd:4.2.0"       # pinned; bump deliberately
REDIS_IMAGE="redis:7.4.11-alpine"        # pinned; bump deliberately
UNBOUND_IMAGE="pyx-unbound:alpine3.24.2" # built below from ./unbound (Alpine's unbound package)
NET="rspamd-net"
SUBNET="172.30.53.0/24"                  # fixed, so the resolver has a stable address
RESOLVER_IP="172.30.53.53"
CONF="/etc/rspamd-docker"                # local.d / override.d mounted read-only
SECRET="/etc/pyexchangeserver/rspamd-controller.password"
ENV_FILE="/etc/pyexchangeserver/pyexchange.env"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

install -d -m 0755 "$CONF/local.d" "$CONF/override.d"

if [[ ! -s "$SECRET" ]]; then
  umask 077
  head -c 32 /dev/urandom | base64 | tr -d '/+=\n' | head -c 32 > "$SECRET"
fi
chmod 0600 "$SECRET"

# Hash the controller password INSIDE a throwaway container, via a read-only mount of $SECRET itself
# The old `docker run ... rspamadm pw -p "$(cat "$SECRET")"` put the plaintext in
# the docker client's /proc/<pid>/cmdline, readable by every local account for the whole run (about
# 1 s). Now the docker client never has it as an argument or in its environment, and no copy of it
# is made: only rspamadm, inside the container, gets it as an argument, for the moment the hash
# takes (0.2-0.3 s measured). A container's processes show in the host's /proc too (no hidepid
# here), so that moment is shorter, not gone. A failed hash, a broken mount or an empty
# password stops the script here, before any config is written or any running container is touched.
# --user 0:0: the image runs as 11333:11333, which cannot read the 0600 secret; this only hashes.
HASH="$(docker run --rm --user 0:0 --mount "type=bind,source=$SECRET,target=/pw,readonly" \
  "$RSPAMD_IMAGE" sh -c 'p="$(cat /pw)" && [ -n "$p" ] && exec rspamadm pw -p "$p"')" \
  || { echo "ERROR: could not hash the controller password with rspamadm" >&2; exit 1; }

# Controller: password-protected (requests arrive from the docker gateway, not 127.0.0.1, so
# secure_ip never matches); no client-named file/shm inputs on either TCP listener.
cat > "$CONF/override.d/worker-controller.inc" <<CONTROLLER
count = 1;
password = "$HASH";
enable_password = "$HASH";
secure_ip = "127.0.0.1";
secure_ip = "::1";
static_dir = "\${WWWDIR}";
allow_file_and_shm_inputs = false;
CONTROLLER
cat > "$CONF/local.d/worker-normal.inc" <<'NORMAL'
allow_file_and_shm_inputs = false;
NORMAL
cat > "$CONF/local.d/redis.conf" <<'REDIS'
servers = "rspamd-redis:6379";
REDIS
cat > "$CONF/local.d/classifier-bayes.conf" <<'BAYES'
backend = "redis";
autolearn = false;   # learn only from the user's own Junk / Not-Junk moves
BAYES
# DNSBL/URIBL lookups go to the private recursive resolver: Spamhaus and DNSWL refuse queries that
# arrive through shared resolvers (the box's Hetzner resolvers -> *_BLOCKED_OPENRESOLVER).
cat > "$CONF/local.d/options.inc" <<OPTIONS
dns {
  nameserver = ["$RESOLVER_IP:53"];
}
OPTIONS
# The proxy and fuzzy workers are not used: the server talks to the normal worker directly.
cat > "$CONF/override.d/worker-proxy.inc" <<'PROXY'
enabled = false;
PROXY
cat > "$CONF/override.d/worker-fuzzy.inc" <<'FUZZY'
enabled = false;
FUZZY
chmod 0644 "$CONF"/local.d/* "$CONF"/override.d/*

docker build -q -t "$UNBOUND_IMAGE" "$HERE/unbound" >/dev/null

docker rm -f rspamd rspamd-redis rspamd-unbound >/dev/null 2>&1 || true
if docker network inspect "$NET" >/dev/null 2>&1 \
   && [[ "$(docker network inspect "$NET" -f '{{range .IPAM.Config}}{{.Subnet}}{{end}}')" != "$SUBNET" ]]; then
  docker network rm "$NET" >/dev/null
fi
docker network inspect "$NET" >/dev/null 2>&1 || docker network create --subnet "$SUBNET" "$NET" >/dev/null
docker volume inspect rspamd-redis-data >/dev/null 2>&1 || docker volume create rspamd-redis-data >/dev/null
docker volume inspect rspamd-data >/dev/null 2>&1 || docker volume create rspamd-data >/dev/null

docker run -d --name rspamd-unbound --restart unless-stopped \
  --network "$NET" --ip "$RESOLVER_IP" \
  --memory 128m \
  "$UNBOUND_IMAGE" >/dev/null

docker run -d --name rspamd-redis --restart unless-stopped \
  --network "$NET" \
  --memory 256m \
  -v rspamd-redis-data:/data \
  "$REDIS_IMAGE" redis-server --save 300 10 --appendonly no --maxmemory 192mb --maxmemory-policy allkeys-lru >/dev/null

docker run -d --name rspamd --restart unless-stopped \
  --network "$NET" \
  --memory 512m \
  -e RSPAMD_LOCAL_ADDR=0.0.0.0 \
  -p 127.0.0.1:11333:11333 -p 127.0.0.1:11334:11334 \
  -v "$CONF/local.d:/etc/rspamd/local.d:ro" \
  -v "$CONF/override.d:/etc/rspamd/override.d:ro" \
  -v rspamd-data:/var/lib/rspamd \
  "$RSPAMD_IMAGE" >/dev/null

if ! grep -q '^PYEXCHANGE_RSPAMD_PASSWORD=' "$ENV_FILE" 2>/dev/null; then
  echo "NOTE: add to $ENV_FILE: PYEXCHANGE_RSPAMD_URL=http://127.0.0.1:11333 and PYEXCHANGE_RSPAMD_PASSWORD=<contents of $SECRET>"
fi
echo "rspamd + rspamd-redis + rspamd-unbound started"
