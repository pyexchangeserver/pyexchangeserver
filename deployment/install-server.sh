#!/usr/bin/env bash
# install-server.sh [--dry-run] [--destdir DIR] [--source DIR] [--uv-bin FILE] [--no-start]
#
# The one command on a NEW box. Run as root, from a checkout of the code:
#     sudo deployment/install-server.sh
# It is idempotent: run it again to refresh the code and units; the env file, the database and the
# keys are never overwritten.
#
# What it does:
#   * checks the OS (Linux with systemd, Debian or Ubuntu family) and that it is root;
#   * installs uv if missing (the official installer, into /usr/local/bin; or --uv-bin FILE);
#   * makes the account `pyexchange` (no login) and /var/lib/pyexchange;
#   * puts the code in /opt/pyexchangeserver (root-owned, read-only to the server): a git clone of the
#     source's commit when the source is a git checkout (pyx-deploy then moves it to later releases),
#     a copy otherwise; an existing checkout there is left for pyx-deploy; then `uv sync --frozen
#     --no-dev` there;
#   * writes /etc/pyexchangeserver/pyexchange.env only if it is absent: the database URL, the setup
#     port (PYEXCHANGE_SETUP_PORT=8445), the DKIM directory and the state directory;
#   * installs the ops tooling and units (deployment/ops/install.sh --no-credentials-yet: the monitor,
#     backup and alert units, installed and not enabled; the wizard's buttons enable them and the
#     helper writes the backup and alert credentials later; Litestream's binary is not needed here);
#   * installs the unit deployment/ops/pyexchangeserver-nonroot.service as pyexchangeserver.service
#     and the admin helper (pyx-admin-helper) with its socket group set to that account;
#   * starts both and prints the setup URL, the one-hour token and the certificate fingerprint.
#
# Backups additionally need Litestream's binary, which is not on a new box: the wizard and the backups
# panel say how to get it (deployment/ops/install.sh --litestream-bin FILE).
#
# --dry-run   print every step, change nothing.
# --destdir   stage the files under DIR (no account, no uv sync, no systemctl, no start): for
#             inspection and for the tests.
# --source    the code to install (default: the checkout this script is in).
# --no-start  install, but do not start or enable anything.
#
# Every binary and path can be overridden (PYX_USER, PYX_APP_DIR, PYX_STATE_DIR, PYX_ENV_FILE,
# PYX_DKIM_DIR, PYX_UV, PYX_SYSTEMCTL, PYX_USERADD, PYX_ID, PYX_GETENT, PYX_RUNUSER, PYX_CURL,
# PYX_CHOWN, PYX_OS_RELEASE, PYX_UNIT_DIR, PYX_HELPER_DIR, PYX_HELPER_STATE, PYX_RSPAMD_ETC,
# PYX_SETUP_PORT; PYX_ALLOW_NONROOT=1 lets a test run the live path without being root): production uses the defaults, the tests use shims.

set -uo pipefail

PYX_USER="${PYX_USER:-pyexchange}"
PYX_APP_DIR="${PYX_APP_DIR:-/opt/pyexchangeserver}"
PYX_STATE_DIR="${PYX_STATE_DIR:-/var/lib/pyexchange}"
PYX_ETC_DIR="${PYX_ETC_DIR:-/etc/pyexchangeserver}"
PYX_ENV_FILE="${PYX_ENV_FILE:-$PYX_ETC_DIR/pyexchange.env}"
PYX_DKIM_DIR="${PYX_DKIM_DIR:-$PYX_ETC_DIR/dkim}"
PYX_SETUP_PORT="${PYX_SETUP_PORT:-8445}"
PYX_UV="${PYX_UV:-uv}"
PYX_SYSTEMCTL="${PYX_SYSTEMCTL:-systemctl}"
PYX_USERADD="${PYX_USERADD:-useradd}"
PYX_ID="${PYX_ID:-id}"
PYX_GETENT="${PYX_GETENT:-getent}"
PYX_RUNUSER="${PYX_RUNUSER:-runuser}"
PYX_CURL="${PYX_CURL:-curl}"
PYX_CHOWN="${PYX_CHOWN:-chown}"
PYX_OS_RELEASE="${PYX_OS_RELEASE:-/etc/os-release}"
PYX_UNIT_DIR="${PYX_UNIT_DIR:-/etc/systemd/system}"
PYX_HELPER_DIR="${PYX_HELPER_DIR:-/usr/local/lib/pyx-ops}"
PYX_HELPER_STATE="${PYX_HELPER_STATE:-/var/lib/pyx-admin-helper}"
PYX_RSPAMD_ETC="${PYX_RSPAMD_ETC:-/etc/rspamd-docker}"
PYX_SYSTEMD_RUN_DIR="${PYX_SYSTEMD_RUN_DIR:-/run/systemd/system}"
PYX_OPS_INSTALL="${PYX_OPS_INSTALL:-}"                      # tests: a shim for deployment/ops/install.sh
PYX_WAIT_SECONDS="${PYX_WAIT_SECONDS:-90}"
export PATH="/usr/local/bin:${HOME:-/root}/.local/bin:$PATH"

HERE="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
SOURCE="$(dirname "$HERE")"
DESTDIR=""; DRY=0; START=1; UV_BIN=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --no-start) START=0 ;;
    --destdir) DESTDIR="${2:?--destdir needs a directory}"; shift ;;
    --source) SOURCE="${2:?--source needs a directory}"; shift ;;
    --uv-bin) UV_BIN="${2:?--uv-bin needs a file}"; shift ;;
    -h|--help) sed -n '2,36p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 1 ;;
  esac
  shift
done

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
d() { printf '%s%s' "$DESTDIR" "$1"; }                      # a path under DESTDIR
# live: this run really changes the machine (not a dry run, not a staging copy)
LIVE=1; [[ $DRY -eq 1 || -n "$DESTDIR" ]] && LIVE=0
# step: announce; run only when something is to be written (a dry run prints, never runs)
step() { local msg="$1"; shift; if [[ $DRY -eq 1 ]]; then say "[dry-run] would: $msg"; else say "$msg"; "$@"; fi; }
# sys: a step that changes the machine itself (accounts, packages, services): not under --destdir
sys() {
  local msg="$1"; shift
  if [[ $DRY -eq 1 ]]; then say "[dry-run] would: $msg"
  elif [[ -n "$DESTDIR" ]]; then say "(--destdir: skipping: $msg)"
  else say "$msg"; "$@"; fi
}
# owned: chown only when really installing
owned() { [[ $LIVE -eq 1 ]] && "$PYX_CHOWN" "$@"; return 0; }

# ---- 1. the machine ----------------------------------------------------------------------------
check_machine() {
  [[ "$(uname -s)" == Linux ]] || die "this installer is for Linux"
  if [[ -r "$PYX_OS_RELEASE" ]]; then
    local id like; id="$(. "$PYX_OS_RELEASE"; printf '%s' "${ID:-}")"; like="$(. "$PYX_OS_RELEASE"; printf '%s' "${ID_LIKE:-}")"
    case " $id $like " in
      *" debian "*|*" ubuntu "*) ;;
      *) say "note: $id is not Debian or Ubuntu; this installer is only tested there" ;;
    esac
  else
    say "note: $PYX_OS_RELEASE is not readable; not checking the distribution"
  fi
  if [[ $LIVE -eq 1 ]]; then
    [[ $EUID -eq 0 || "${PYX_ALLOW_NONROOT:-0}" == 1 ]] || die "run as root (sudo), or use --dry-run / --destdir"
    [[ -d "$PYX_SYSTEMD_RUN_DIR" ]] || die "systemd is not running here: this installer needs it"
  fi
  [[ -f "$SOURCE/pyproject.toml" && -f "$SOURCE/uv.lock" ]] || die "$SOURCE is not a checkout of the code (no pyproject.toml / uv.lock); use --source DIR"
  [[ -f "$SOURCE/deployment/ops/pyexchangeserver-nonroot.service" ]] || die "$SOURCE has no deployment/ops/pyexchangeserver-nonroot.service"
}

# ---- 2. uv --------------------------------------------------------------------------------------
ensure_uv() {
  if command -v "$PYX_UV" >/dev/null 2>&1; then say "uv: found $(command -v "$PYX_UV")"; return 0; fi
  if [[ -n "$UV_BIN" ]]; then
    [[ -x "$UV_BIN" ]] || die "$UV_BIN is not an executable file"
    sys "install $UV_BIN as /usr/local/bin/uv" install -D -m 0755 "$UV_BIN" /usr/local/bin/uv
    return 0
  fi
  # the official installer; it needs the network, which is why --uv-bin exists
  sys "install uv with the official installer into /usr/local/bin" \
    bash -c "set -o pipefail; '$PYX_CURL' -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh" \
    || die "could not install uv; download it yourself and pass --uv-bin FILE"
}

# ---- 3. the account and the directories ------------------------------------------------------------
ensure_user() {
  if [[ $LIVE -eq 1 ]] && "$PYX_GETENT" passwd "$PYX_USER" >/dev/null 2>&1; then
    say "account $PYX_USER: exists"
  else
    sys "make the account $PYX_USER (no login, home $PYX_STATE_DIR)" \
      "$PYX_USERADD" --system --user-group --home-dir "$PYX_STATE_DIR" --no-create-home \
        --shell /usr/sbin/nologin "$PYX_USER"
  fi
}

ensure_dirs() {
  step "make $PYX_STATE_DIR (the database, the certificates)" install -d -m 0750 "$(d "$PYX_STATE_DIR")"
  step "make $PYX_ETC_DIR" install -d -m 0755 "$(d "$PYX_ETC_DIR")"
  step "make $PYX_DKIM_DIR (the DKIM keys; the server may write only here under /etc)" install -d -m 0700 "$(d "$PYX_DKIM_DIR")"
  step "make $PYX_HELPER_STATE (the helper's state)" install -d -m 0700 "$(d "$PYX_HELPER_STATE")"
  step "make $PYX_RSPAMD_ETC (rspamd's configuration)" install -d -m 0755 "$(d "$PYX_RSPAMD_ETC")"
  [[ $DRY -eq 1 ]] || owned "$PYX_USER:$PYX_USER" "$(d "$PYX_STATE_DIR")" "$(d "$PYX_DKIM_DIR")"
}

# ---- 4. the code ------------------------------------------------------------------------------------------
install_code() {
  local app; app="$(d "$PYX_APP_DIR")"
  if [[ "$(readlink -f "$SOURCE")" == "$(readlink -f "$app" 2>/dev/null)" ]]; then
    say "code: $SOURCE is already $PYX_APP_DIR"
  elif [[ -e "$app/.git" ]]; then
    # A checkout already: the code moves by pyx-deploy (database copy, migration, smoke, way back).
    say "code: $PYX_APP_DIR is a git checkout; move it to a release with: pyx-deploy <tag or commit>"
  elif git -C "$SOURCE" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
      && [[ ! -e "$app" || -z "$(ls -A "$app" 2>/dev/null)" ]]; then
    # A checkout of the source's commit, so that pyx-deploy and pyx-rollback can move it later.
    local commit origin
    commit="$(git -C "$SOURCE" rev-parse HEAD)"
    origin="$(git -C "$SOURCE" remote get-url origin 2>/dev/null || readlink -f "$SOURCE")"
    [[ -z "$(git -C "$SOURCE" status --porcelain --untracked-files=no 2>/dev/null)" ]] \
      || say "note: $SOURCE has uncommitted changes; $PYX_APP_DIR gets its commit ${commit:0:12} without them"
    step "clone the code ($SOURCE at ${commit:0:12}) into $PYX_APP_DIR" bash -c '
      set -e; umask 022
      git clone --quiet --no-hardlinks "$1" "$2"
      git -C "$2" checkout --quiet --detach "$3"
      git -C "$2" remote set-url origin "$4"' _ "$SOURCE" "$app" "$commit" "$origin"
  else
    step "copy the code from $SOURCE to $PYX_APP_DIR" bash -c '
      set -e; umask 022; mkdir -p "$2"
      tar -C "$1" --exclude=.git --exclude=.venv --exclude=.uv-python --exclude="__pycache__" \
          --exclude="*.pyc" --exclude="*.db" --exclude="*.db-wal" --exclude="*.db-shm" \
          --exclude=captures --exclude=.pytest_cache --exclude=.ruff_cache --exclude=.claude -cf - . \
        | tar -C "$2" -xf -' _ "$SOURCE" "$app"
  fi
  if [[ $LIVE -eq 1 ]]; then
    say "install the dependencies (uv sync --frozen --no-dev)"
    # Python, if uv has to fetch one, goes inside the app directory: the account must be able to read it
    ( cd "$PYX_APP_DIR" && umask 022 && UV_PYTHON_INSTALL_DIR="$PYX_APP_DIR/.uv-python" \
        "$PYX_UV" sync --frozen --no-dev ) || die "uv sync failed (needs Python 3.12 or newer; uv can fetch it from the network)"
    [[ -x "$PYX_APP_DIR/.venv/bin/pyexchange" ]] || die "$PYX_APP_DIR/.venv/bin/pyexchange is missing after uv sync"
  else
    sys "install the dependencies (uv sync --frozen --no-dev in $PYX_APP_DIR)" true
  fi
}

# ---- 5. the env file (written once) -------------------------------------------------------------------------
write_env() {
  local f; f="$(d "$PYX_ENV_FILE")"
  if [[ -e "$f" ]]; then say "env file: $PYX_ENV_FILE exists, left as it is"; return 0; fi
  step "write $PYX_ENV_FILE (database, setup port, DKIM directory, state directory, mail ports)" bash -c '
    set -e; umask 077; mkdir -p "$(dirname "$1")"
    cat > "$1" <<ENV
# Written by install-server.sh. The setup wizard stores everything else in the database.
PYEXCHANGE_DATABASE_URL=sqlite+pysqlite:///$2/pyexchange.db
PYEXCHANGE_SETUP_PORT=$3
PYEXCHANGE_DKIM_DIR=$4
PYEXCHANGE_STATE_DIR=$2
PYEXCHANGE_SMTP_PORT=25
PYEXCHANGE_MSA_SUBMISSION_PORT=587
PYEXCHANGE_MSA_SMTPS_PORT=465
ENV
    chmod 0640 "$1"' _ "$f" "$PYX_STATE_DIR" "$PYX_SETUP_PORT" "$PYX_DKIM_DIR"
  [[ $DRY -eq 1 ]] || owned "root:$PYX_USER" "$f"
}

# ---- 6a. the ops tooling (monitor, backups, alerts) ------------------------------------------------------------
install_ops() {
  local ops="$SOURCE/deployment/ops" script="$SOURCE/deployment/ops/install.sh"
  [[ $LIVE -eq 1 && -n "$PYX_OPS_INSTALL" ]] && script="$PYX_OPS_INSTALL"   # tests: a shim, live runs only
  local args=(--no-credentials-yet)
  [[ $DRY -eq 1 ]] && args+=(--dry-run)
  [[ -n "$DESTDIR" ]] && args+=(--destdir "$DESTDIR")
  say "install the ops tooling and units (nothing enabled)"
  bash "$script" "${args[@]}" || die "$ops/install.sh failed (see above)"
  # the tooling looks for the code under /root by default; on this box it is $PYX_APP_DIR
  step "tell the monitor, the config backup and the restore drill where the code is" bash -c '
    set -e; for u in pyx-monitor pyx-config-backup pyx-restore-drill pyx-dmarc-digest; do
      dir="$1/$u.service.d"; mkdir -p "$dir"
      printf "# Written by install-server.sh.\n[Service]\nEnvironment=PYX_OPS_APP_DIR=%s\nEnvironment=PYX_OPS_ETC_DIR=%s\n" "$2" "$3" > "$dir/nonroot.conf"
    done' _ "$(d "$PYX_UNIT_DIR")" "$PYX_APP_DIR" "$PYX_ETC_DIR"
}

# ---- 6. units and the helper ---------------------------------------------------------------------------------
install_units() {
  local ops="$SOURCE/deployment/ops" uid="" uids="0"
  if [[ $LIVE -eq 1 ]]; then uid="$("$PYX_ID" -u "$PYX_USER")" || die "no such account: $PYX_USER"; uids="0,$uid"; fi
  step "install the server unit" install -D -m 0644 "$ops/pyexchangeserver-nonroot.service" "$(d "$PYX_UNIT_DIR")/pyexchangeserver.service"
  step "install the admin helper" install -D -m 0755 "$ops/pyx_admin_helper.py" "$(d "$PYX_HELPER_DIR")/pyx_admin_helper.py"
  step "install the helper's socket and service" bash -c '
    set -e; install -D -m 0644 "$1/pyx-admin-helper.socket" "$2/pyx-admin-helper.socket"
    install -D -m 0644 "$1/pyx-admin-helper.service" "$2/pyx-admin-helper.service"' _ "$ops" "$(d "$PYX_UNIT_DIR")"
  step "set the helper's socket group to $PYX_USER" bash -c '
    set -e; mkdir -p "$1/pyx-admin-helper.socket.d"
    printf "[Socket]\nSocketGroup=%s\n" "$2" > "$1/pyx-admin-helper.socket.d/nonroot.conf"' _ "$(d "$PYX_UNIT_DIR")" "$PYX_USER"
  step "point the helper at $PYX_APP_DIR and let $PYX_USER ask" bash -c '
    set -e; dir="$1/pyx-admin-helper.service.d"; mkdir -p "$dir"
    cat > "$dir/nonroot.conf" <<UNIT
# Written by install-server.sh: the layout with a dedicated account.
[Service]
Environment=PYX_HELPER_ALLOWED_UIDS=$3
# only where the database is: the helper runs nothing from the code tree, and its PATH has none of it
Environment=PYX_HELPER_APP_DIR=$2
# files the helper creates (a database file after settings-revert) stay usable by the server
Group=$4
UMask=0007
ReadWritePaths=
ReadWritePaths=$5 $6 $7 $8 $9
UNIT' _ "$(d "$PYX_UNIT_DIR")" "$PYX_APP_DIR" "$uids" "$PYX_USER" "$PYX_HELPER_STATE" "$PYX_ETC_DIR" "$PYX_RSPAMD_ETC" "$PYX_UNIT_DIR" "$PYX_STATE_DIR"
  [[ $LIVE -eq 1 ]] || say "note: without a real run the helper is told only about root; run again without --destdir"
  sys "reload systemd" "$PYX_SYSTEMCTL" daemon-reload
}

# ---- 7. start, and say how to get in ---------------------------------------------------------------------------
start_and_announce() {
  if [[ $START -eq 0 ]]; then say "not starting anything (--no-start)"; return 0; fi
  sys "enable and start the helper socket and the server" \
    "$PYX_SYSTEMCTL" enable --now pyx-admin-helper.socket pyexchangeserver.service || die "the service did not start: journalctl -u pyexchangeserver -n 50"
  if [[ $LIVE -eq 0 ]]; then
    sys "print the setup URL, the token and the certificate fingerprint" true
    return 0
  fi
  # the server makes its certificate when it starts; wait for it, then ask for a fresh token
  local waited=0 cert="$PYX_STATE_DIR/setup/setup-cert.pem"
  while [[ ! -s "$cert" && $waited -lt $PYX_WAIT_SECONDS ]]; do sleep 1; waited=$((waited + 1)); done
  say ""
  if "$PYX_RUNUSER" -u "$PYX_USER" -- bash -c 'set -a; . "$1"; set +a; exec "$2/.venv/bin/pyexchange-admin" setup-url' _ \
        "$PYX_ENV_FILE" "$PYX_APP_DIR"; then
    say ""
    say "Open the URL from a browser on your computer. Compare the fingerprint with the one the browser shows."
    say "(This token replaced the one in the journal. After an hour: run pyexchange-admin setup-url as $PYX_USER for a new one.)"
  else
    say "No setup is waiting (it may be finished already). Status: systemctl status pyexchangeserver"
  fi
}

check_machine
ensure_uv
ensure_user
ensure_dirs
install_code
write_env
install_ops
install_units
start_and_announce
