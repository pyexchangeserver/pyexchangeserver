#!/usr/bin/env bash
# install.sh [--dry-run] [--destdir DIR] [--litestream-bin FILE] [--litestream-sha256 HEX] [--enable]
#            [--no-credentials-yet]
#
# Install the ops tooling from this directory onto the box. Idempotent. Run as root from the repo:
#     deployment/ops/install.sh --litestream-bin /path/to/verified/litestream
#
# Installs (nothing is started unless --enable):
#   /usr/local/bin/litestream                 the Litestream 0.5.x binary you checked (version-verified)
#   /usr/local/lib/pyx-ops/                   pyxops package, lib.sh, deploy.sh, rollback.sh and a venv with
#                                             pinned, hash-checked boto3 -- independent of the app checkout,
#                                             so a rollback of the checkout can never remove the tooling
#   /usr/local/sbin/pyx-deploy, pyx-rollback  symlinks to deploy.sh / rollback.sh
#   /usr/local/sbin/pyx-litestream            litestream with the box config + credentials loaded
#   /etc/pyexchangeserver/litestream.yml      kept if it exists (the new one is written beside it as .new)
#   /usr/local/lib/pyx-ops/pyx_admin_helper.py  the admin panel's root helper (stdlib only), with
#                                             /etc/systemd/system/pyx-admin-helper.socket + .service
#   /usr/local/lib/pyx-ops/rspamd/            run_rspamd_docker.sh with its local.d and unbound files: the helper runs
#                                             THIS copy, never the checkout's (the server can write the checkout)
#   /etc/systemd/system/litestream.service, pyx-*.service, pyx-*.timer (incl. the weekly DMARC digest)
#   /var/lib/litestream, /var/lib/pyx-monitor, /var/lib/pyx-deploy, /var/lib/pyx-admin-helper  (mode 0700)
#   /etc/rspamd-docker                        (0755; rspamd's config, written by run_rspamd_docker.sh)
#
# --no-credentials-yet  a NEW box (install-server.sh): install everything but require neither the backup
#                 credentials nor the Litestream binary, and enable nothing. The admin panel's helper writes
#                 backup/s3.env, ssec.key and ntfy.env later (backup-configure, alerts-configure) and
#                 enables the units; backups also need the Litestream binary (install.sh --litestream-bin).
# --destdir DIR   install under DIR instead of / and skip systemctl / venv creation (staging a copy for
#                 inspection; the tests use it). --dry-run prints the steps and changes nothing.

set -uo pipefail
HERE="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
DESTDIR=""; DRY=0; ENABLE=0; NOCRED=0; LS_BIN=""; LS_SHA=""
EXPECT_LS_VERSION="${EXPECT_LS_VERSION:-0.5.}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --enable) ENABLE=1 ;;
    --no-credentials-yet) NOCRED=1 ;;
    --destdir) DESTDIR="${2:?--destdir needs a directory}"; shift ;;
    --litestream-bin) LS_BIN="${2:?}"; shift ;;
    --litestream-sha256) LS_SHA="${2:?}"; shift ;;
    -h|--help) sed -n '2,30p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 1 ;;
  esac
  shift
done

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
d() { printf '%s%s' "$DESTDIR" "$1"; }                    # path under DESTDIR
act() { if [[ $DRY -eq 1 ]]; then say "[dry-run] $*"; else "$@"; fi; }

[[ $NOCRED -eq 0 || $ENABLE -eq 0 ]] || die "--no-credentials-yet enables nothing: do not combine it with --enable"
[[ -n "$DESTDIR" || $DRY -eq 1 || $EUID -eq 0 ]] || die "run as root (or use --dry-run / --destdir)"
for f in "$HERE/pyxops/__init__.py" "$HERE/litestream.yml" "$HERE/deploy.sh" "$HERE/pyx-litestream" "$HERE/requirements-ops.txt" \
         "$HERE/pyx_admin_helper.py" "$HERE/pyx-admin-helper.socket" "$HERE/pyx-admin-helper.service" \
         "$HERE/../rspamd/run_rspamd_docker.sh" "$HERE/../rspamd/unbound/Dockerfile" "$HERE/../rspamd/unbound/unbound.conf"; do
  [[ -f "$f" ]] || die "incomplete source tree: $f is missing"
done

# ---- the system Python: the helper's unit and the ops venv run on it, and the code needs 3.11+ ----------
SYSTEM_PYTHON="${PYX_SYSTEM_PYTHON:-/usr/bin/python3}"
if ! "$SYSTEM_PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  msg="$SYSTEM_PYTHON is missing or older than Python 3.11, which the admin helper and the ops tooling need (Debian 12 or Ubuntu 22.04 and newer have it, or install python3.11 and point PYX_SYSTEM_PYTHON at it; the helper's unit runs /usr/bin/python3)"
  if [[ -n "$DESTDIR" ]]; then say "note: $msg"; else die "$msg"; fi
fi

# ---- preconditions on the box (warn only under --destdir/--dry-run) -------------------------------
B=/etc/pyexchangeserver/backup
missing=()
for f in "$B/s3.env" "$B/ssec.key" "$B/ntfy.env"; do [[ -s "$f" ]] || missing+=("$f"); done
if [[ $NOCRED -eq 1 ]]; then
  say "note: no credentials yet; the admin panel writes ${missing[*]:-nothing} later"
elif [[ ${#missing[@]} -gt 0 ]]; then
  if [[ -z "$DESTDIR" && $DRY -eq 0 ]]; then die "missing (root-only, created by the owner/orchestrator): ${missing[*]}"; fi
  say "note: not present here: ${missing[*]}"
fi

# ---- litestream binary ------------------------------------------------------------------------------
if [[ -n "$LS_BIN" ]]; then
  [[ -x "$LS_BIN" ]] || die "$LS_BIN is not an executable file"
  ver="$("$LS_BIN" version 2>/dev/null || true)"
  [[ "$ver" == ${EXPECT_LS_VERSION}* ]] || die "$LS_BIN reports version '$ver', expected ${EXPECT_LS_VERSION}x"
  if [[ -n "$LS_SHA" ]]; then
    got="$(sha256sum "$LS_BIN" | cut -d' ' -f1)"
    [[ "$got" == "$LS_SHA" ]] || die "sha256 of $LS_BIN is $got, expected $LS_SHA"
  fi
  act install -D -m 0755 "$LS_BIN" "$(d /usr/local/bin/litestream)"
  say "litestream $ver -> /usr/local/bin/litestream"
elif [[ ! -x "$(d /usr/local/bin/litestream)" && $NOCRED -eq 1 ]]; then
  say "note: the Litestream binary is not installed, so backups cannot start yet. Download the 0.5.x release from"
  say "      https://github.com/benbjohnson/litestream/releases, check its checksum, then run:"
  say "      deployment/ops/install.sh --litestream-bin /path/to/litestream"
elif [[ ! -x "$(d /usr/local/bin/litestream)" ]]; then
  die "no litestream binary installed: pass --litestream-bin FILE (the checksum-verified 0.5.x release)"
fi

# ---- the tooling -------------------------------------------------------------------------------------
LIB="$(d /usr/local/lib/pyx-ops)"
act install -d -m 0755 "$LIB" "$LIB/pyxops"
for f in "$HERE"/pyxops/*.py; do act install -m 0644 "$f" "$LIB/pyxops/$(basename "$f")"; done
act find "$LIB/pyxops" -name '__pycache__' -prune -exec rm -rf {} +
for f in lib.sh deploy.sh rollback.sh pyx_admin_helper.py; do act install -m 0755 "$HERE/$f" "$LIB/$f"; done
act install -m 0644 "$HERE/requirements-ops.txt" "$LIB/requirements-ops.txt"
# rspamd's script and the files it builds from, root-owned, for the admin helper
RSP="$HERE/../rspamd"
act install -d -m 0755 "$LIB/rspamd" "$LIB/rspamd/local.d" "$LIB/rspamd/unbound"
act install -m 0755 "$RSP/run_rspamd_docker.sh" "$LIB/rspamd/run_rspamd_docker.sh"
for f in "$RSP"/local.d/* "$RSP"/unbound/*; do
  [[ -f "$f" ]] || continue
  act install -m 0644 "$f" "$LIB/rspamd/${f#"$RSP"/}"
done
act install -d -m 0755 "$(d /usr/local/sbin)"
act ln -sfn /usr/local/lib/pyx-ops/deploy.sh "$(d /usr/local/sbin/pyx-deploy)"
act ln -sfn /usr/local/lib/pyx-ops/rollback.sh "$(d /usr/local/sbin/pyx-rollback)"
act install -m 0755 "$HERE/pyx-litestream" "$(d /usr/local/sbin/pyx-litestream)"

if [[ -z "$DESTDIR" ]]; then
  if [[ ! -x "$LIB/venv/bin/python" ]]; then act uv venv --quiet --python "$SYSTEM_PYTHON" "$LIB/venv"; fi
  act uv pip install --quiet --python "$LIB/venv/bin/python" --require-hashes -r "$LIB/requirements-ops.txt"
else
  say "(--destdir: skipping the venv)"
fi

# ---- config and state directories ---------------------------------------------------------------------
act install -d -m 0755 "$(d /etc/pyexchangeserver)"
CONF="$(d /etc/pyexchangeserver/litestream.yml)"
if [[ -f "$CONF" ]] && ! cmp -s "$HERE/litestream.yml" "$CONF"; then
  act install -m 0644 "$HERE/litestream.yml" "$CONF.new"
  say "kept your existing $CONF; the repo version is beside it as litestream.yml.new (diff them)"
else
  act install -m 0644 "$HERE/litestream.yml" "$CONF"
fi
act install -d -m 0700 "$(d /var/lib/litestream)" "$(d /var/lib/pyx-monitor)" "$(d /var/lib/pyx-deploy)" \
  "$(d /var/lib/pyx-admin-helper)"
act install -d -m 0755 "$(d /etc/rspamd-docker)"

# ---- units ------------------------------------------------------------------------------------------------
for u in litestream.service pyx-config-backup.service pyx-config-backup.timer \
         pyx-restore-drill.service pyx-restore-drill.timer pyx-monitor.service pyx-monitor.timer \
         pyx-dmarc-digest.service pyx-dmarc-digest.timer pyx-admin-helper.socket pyx-admin-helper.service; do
  act install -D -m 0644 "$HERE/$u" "$(d /etc/systemd/system/$u)"
done
if [[ -z "$DESTDIR" ]]; then act systemctl daemon-reload; fi

# ---- start ----------------------------------------------------------------------------------------------------
if [[ $NOCRED -eq 1 ]]; then
  say "Installed, nothing enabled. The admin panel (or the setup wizard) turns the monitor and backups on."
elif [[ $ENABLE -eq 1 && -z "$DESTDIR" ]]; then
  act systemctl enable --now litestream.service
  act systemctl enable --now pyx-config-backup.timer pyx-restore-drill.timer pyx-monitor.timer
  act systemctl enable --now pyx-dmarc-digest.timer
  act systemctl enable --now pyx-admin-helper.socket
  say "enabled: litestream + the four timers + the admin helper socket"
else
  cat <<'NEXT'

Installed, nothing started. Bring it up in this order (docs/operations.md "Backups"):
  systemctl start litestream.service && pyx-litestream list
  systemctl start pyx-config-backup.service && journalctl -u pyx-config-backup -n 5 --no-pager
  systemctl start pyx-restore-drill.service && journalctl -u pyx-restore-drill -n 5 --no-pager
  (cd /usr/local/lib/pyx-ops && venv/bin/python -m pyxops.monitor --dry-run)
  systemctl enable --now litestream.service pyx-config-backup.timer pyx-restore-drill.timer pyx-monitor.timer
  (weekly DMARC digest, once the report mailbox exists: docs/operations.md "Mail front-door hardening")
  systemctl enable --now pyx-dmarc-digest.timer
  (the admin panel's helper; --enable does this too)
  systemctl enable --now pyx-admin-helper.socket
NEXT
fi
