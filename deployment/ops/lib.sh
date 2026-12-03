#!/usr/bin/env bash
# Shared by deploy.sh and rollback.sh (sourced, never run). The defaults are the systemd layout of
# docs/decisions.md PD-5, and every path / binary can be overridden with a PYX_* variable or in
# /etc/pyexchangeserver/ops.env (sourced here when present; the Python tooling reads the same file);
# the tests point them at a scratch repo and shims. Nothing in here touches the database or restarts
# anything unless a function says so.

PYX_OPS_ENV="${PYX_OPS_ENV:-/etc/pyexchangeserver/ops.env}"
if [[ -r "$PYX_OPS_ENV" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$PYX_OPS_ENV"
  set +a
fi

export HOME="${HOME:-$(getent passwd "$(id -u)" | cut -d: -f6)}"   # a transient systemd unit (systemd-run) may start without one; uv needs it
export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"   # uv, when installed for the account that runs this

PYX_APP_DIR="${PYX_APP_DIR:-/opt/pyexchangeserver}"
PYX_SERVICE="${PYX_SERVICE:-pyexchangeserver}"
PYX_STATE_DIR="${PYX_STATE_DIR:-/var/lib/pyexchange}"
PYX_DB_FILE="${PYX_DB_FILE:-$PYX_STATE_DIR/pyexchange.db}"
PYX_BACKUP_DIR="${PYX_BACKUP_DIR:-/var/backups/pyexchangeserver}"
PYX_ENV_FILE="${PYX_ENV_FILE:-/etc/pyexchangeserver/pyexchange.env}"
PYX_DEPLOY_STATE_DIR="${PYX_DEPLOY_STATE_DIR:-/var/lib/pyx-deploy}"
PYX_SYSTEMCTL="${PYX_SYSTEMCTL:-systemctl}"
PYX_UV="${PYX_UV:-uv}"
PYX_ALEMBIC="${PYX_ALEMBIC:-$PYX_APP_DIR/.venv/bin/alembic}"
PYX_GIT="${PYX_GIT:-git}"
PYX_MAINTENANCE_MINUTES="${PYX_MAINTENANCE_MINUTES:-15}"
PYX_START_TIMEOUT="${PYX_START_TIMEOUT:-90}"
PYX_SMOKE_RETRIES="${PYX_SMOKE_RETRIES:-12}"
PYX_SMOKE_DELAY="${PYX_SMOKE_DELAY:-5}"
PYX_LOCK_FILE="${PYX_LOCK_FILE:-/run/pyx-deploy.lock}"

_HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# where the pyxops package lives: the installed copy if present, else next to this script
if [[ -z "${PYX_OPS_LIB:-}" ]]; then
  if [[ -d /usr/local/lib/pyx-ops/pyxops ]]; then PYX_OPS_LIB=/usr/local/lib/pyx-ops; else PYX_OPS_LIB="$_HERE"; fi
fi
if [[ -z "${PYX_PYTHON:-}" ]]; then
  if [[ -x "$PYX_OPS_LIB/venv/bin/python" ]]; then PYX_PYTHON="$PYX_OPS_LIB/venv/bin/python"; else PYX_PYTHON=python3; fi
fi

DRY=0

say()  { printf '%s %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
die()  { say "ERROR: $*" >&2; exit 1; }
# step: announce, and either run or (dry run) just print
step() {
  local msg="$1"; shift
  if [[ $DRY -eq 1 ]]; then say "[dry-run] would: $msg"; return 0; fi
  say "$msg"
  "$@"
}
pyx() { PYTHONPATH="$PYX_OPS_LIB${PYTHONPATH:+:$PYTHONPATH}" "$PYX_PYTHON" -m "pyxops.$1" "${@:2}"; }
git_app() {
  # the lock descriptor is closed for git: `git gc --auto` detaches and would keep the lock after we exit
  if [[ -n "${_PYX_LOCK_FD:-}" ]]; then "$PYX_GIT" -C "$PYX_APP_DIR" "$@" {_PYX_LOCK_FD}>&-
  else "$PYX_GIT" -C "$PYX_APP_DIR" "$@"; fi
}

notify() {  # notify <priority> <title> <message>   (never fails the caller)
  if [[ -n "${PYX_NOTIFY_CMD:-}" ]]; then "$PYX_NOTIFY_CMD" "$1" "$2" "$3" || true; return 0; fi   # test hook
  pyx notify --priority "$1" --title "$2" --message "$3" >/dev/null 2>&1 || true
}

require_clean_tree() {
  local dirty
  dirty="$(git_app status --porcelain)" || die "cannot read git status in $PYX_APP_DIR"
  if [[ -n "$dirty" ]]; then
    say "the work tree in $PYX_APP_DIR is not clean:" >&2
    printf '%s\n' "$dirty" | head -20 >&2
    die "refusing to deploy over uncommitted changes (commit, stash or discard them first)"
  fi
}

require_root() {
  if [[ "${PYX_ALLOW_NONROOT:-0}" != 1 && $EUID -ne 0 ]]; then die "run as root"; fi
}

# One pyx-deploy / pyx-rollback at a time: both move the same checkout, run uv sync and migrations, restart the
# service and write the one deploy record, so a second one started meanwhile would corrupt the first. flock(1) on
# $PYX_LOCK_FILE, held on a descriptor for the life of the script (the kernel drops it however the script ends).
# It is in /run, which only root can write: in /run/lock (mode 1777) another user could create the file first
# after a reboot, and fs.protected_regular then refuses root's open, so every deploy and rollback would stop.
# A dry run is read-only and takes none. Anything else that moves the checkout by hand takes the same lock:
#   flock /run/pyx-deploy.lock git -C "$PYX_APP_DIR" ...
acquire_lock() {  # acquire_lock <what this run is>
  [[ $DRY -eq 1 ]] && return 0
  command -v flock >/dev/null 2>&1 || die "flock(1) is not installed: cannot take the deploy lock"
  mkdir -p "$(dirname "$PYX_LOCK_FILE")" 2>/dev/null
  exec {_PYX_LOCK_FD}<>"$PYX_LOCK_FILE" || die "cannot open the lock file $PYX_LOCK_FILE"
  if ! flock -n "$_PYX_LOCK_FD"; then
    local holder; holder="$(head -c 200 "$PYX_LOCK_FILE" 2>/dev/null | head -1)"
    die "another pyx-deploy / pyx-rollback is running${holder:+ ($holder)}; wait for it to finish (lock: $PYX_LOCK_FILE; see $PYX_DEPLOY_STATE_DIR/last_deploy.json)"
  fi
  : > "$PYX_LOCK_FILE"
  printf '%s since %s, pid %s\n' "$1" "$(date -u +%H:%M:%SZ)" "$$" >&"$_PYX_LOCK_FD"
}

maintenance_on()  { [[ $DRY -eq 1 ]] || pyx maintenance on "$PYX_MAINTENANCE_MINUTES" "$1" || true; }
maintenance_off() { [[ $DRY -eq 1 ]] || pyx maintenance off || true; }

sync_deps() { ( cd "$PYX_APP_DIR" && "$PYX_UV" sync --frozen ); }

restart_service() {
  "$PYX_SYSTEMCTL" restart "$PYX_SERVICE" || return 1
  local waited=0
  while (( waited < PYX_START_TIMEOUT )); do
    if [[ "$("$PYX_SYSTEMCTL" is-active "$PYX_SERVICE" 2>/dev/null)" == active ]]; then return 0; fi
    sleep 1; waited=$((waited + 1))
  done
  return 1
}

smoke() {
  # (an explicit status: a bare `return` inside a function called from a trap handler -- the interrupted-deploy
  # recovery -- returns the status of the command that was interrupted, not of the smoke test)
  if [[ -n "${PYX_SMOKE_CMD:-}" ]]; then "$PYX_SMOKE_CMD"; return $?; fi   # test hook
  pyx smoke --retries "$PYX_SMOKE_RETRIES" --delay "$PYX_SMOKE_DELAY"
}

# Database migrations (pyxops.migrate). plan -> "state=<..> current=<..> head=<..>"; the state is one of
# current | pending | ahead | diverged | unstamped | unknown (see the module docstring). <ref> = look at that
# commit's migrations instead of the checked-out ones.
migrate_plan() {  # migrate_plan [<ref>]
  pyx migrate plan --app-dir "$PYX_APP_DIR" --env-file "$PYX_ENV_FILE" --git "$PYX_GIT" ${1:+--ref "$1"} 2>/dev/null \
    || echo "state=unknown current=unknown head=unknown"
}
plan_field() { local f; for f in $1; do [[ "$f" == "$2="* ]] && { printf '%s' "${f#*=}"; return 0; }; done; }
# exit status: 0 at head | 1 failed or refused | 3 the database has diverged from the code's history
migrate_upgrade() { pyx migrate upgrade --app-dir "$PYX_APP_DIR" --env-file "$PYX_ENV_FILE" --alembic "$PYX_ALEMBIC" --git "$PYX_GIT"; }

# If the database is at a revision the code at <sha> does not know, say what that means. Two cases:
#   ahead     the revision is NEWER than that code (it descends from the code's head): how a human downgrades it.
#             <newer-sha> = the commit whose migration files the downgrade needs.
#   diverged  the revision is not in that code's history and the code has revisions the database lacks.
warn_if_db_ahead() {  # warn_if_db_ahead <sha> <newer-sha>
  local plan state current head
  plan="$(migrate_plan "$1")"; state="$(plan_field "$plan" state)"
  current="$(plan_field "$plan" current)"; head="$(plan_field "$plan" head)"
  if [[ "$state" == diverged ]]; then
    cat <<WARN >&2

WARNING: the database is at migration $current, which is NOT in the history of the code at ${1:0:10} (head: $head),
and that code has migrations the database lacks: the database has DIVERGED from it (a sibling branch's migration
left by a test deploy, a regenerated revision id, or a database from elsewhere). Nothing was changed. Check that
this code works against the database; do not deploy forward until it is sorted out (docs/operations.md, Migrations: what a rollback can rely on).
WARN
    return 0
  fi
  [[ "$state" == ahead ]] || return 0
  local dg="${head%%,*}"; [[ "$dg" == none ]] && dg=base
  cat <<WARN >&2

WARNING: the database is at migration $current, which is NEWER than the code at ${1:0:10} (head: $head).
That is normally fine: migrations are additive and backward compatible, so the older code simply ignores the
new column/table. (That is the schema; state the older code does not keep in step, such as S1's held rows, must
be repaired when the newer code comes back -- docs/operations.md, Migrations: what a rollback can rely on.)
The database is NOT downgraded automatically; downgrading is a deliberate human decision (it can drop data). If
you really want it, the older checkout lacks the newer migration files, so use a scratch worktree of the newer
commit, in a fresh directory only root can enter (this runs the checkout's code as root, so not at a fixed path in
/tmp that another user may have made first). The values of $PYX_ENV_FILE reach alembic through its environment,
never through argv:

  d=\$(mktemp -d $PYX_DEPLOY_STATE_DIR/downgrade.XXXXXX)
  git -C $PYX_APP_DIR worktree add "\$d" ${2:0:10}
  PYTHONPATH=$PYX_OPS_LIB $PYX_PYTHON -m pyxops.migrate downgrade ${dg} --app-dir "\$d" --env-file $PYX_ENV_FILE --alembic $PYX_ALEMBIC --git $PYX_GIT
  git -C $PYX_APP_DIR worktree remove --force "\$d"
  # (or restore the pre-deploy database copy instead: see the restore block)
WARN
}

# Rows in the blob store's new form: a message whose body is a row of the blob store and whose
# old column is empty or no longer read. The release before the blob store reads such a row as having no
# message (and its CopyItem would copy none), so the code does not go back across them as it is: they are
# given their old form back first (`pyexchange-admin unshare-blobs`, docs/operations.md, Rolling back across the blob store). pyx-rollback asks
# before it goes back across them; pyx-deploy refuses a target that does not write the form onto a database that holds
# them (deploy.sh), because that is the same journey by another command.
# new_form_counts prints "items=N attachments=N outbound=N total=N" (read only), or nothing if it cannot count.
new_form_counts() { pyx newform count --env-file "$PYX_ENV_FILE" 2>/dev/null || true; }

# A count that could not be made is not a count of none: the helper lives in the installed copy of the tooling
# (/usr/local/lib/pyx-ops), which arrives only with install.sh, so a box whose copy is older than the checkout has no
# `newform` and the check would otherwise vanish without a word, in the one case it exists for. A rollback is the
# emergency exit, so this only says so; it never stops anything.
note_if_uncounted() {  # note_if_uncounted <the counts line>
  [[ -n "$1" ]] && return 0
  say "NOTE: the rows in the blob store's new form could not be counted (python -m pyxops.newform count failed: is the installed tooling current? run deployment/ops/install.sh). If a release that writes that form has served, count them by hand before going on: docs/operations.md, Rolling back across the blob store." >&2
}

# Does the code at <commit> write the blob store's new form? (The accessor, store/accessor.py,
# is what makes `Item.mime_blob`, `OutboundMessage.mime_blob` and `Attachment.content` write head + reference instead of
# the old column, and a release that writes the form reads it.) The commit is not checked out when a deploy is planned, so
# the question is put to git: is that file in its tree? The path is the one thing to change if the accessor ever moves
# (tests/ops/test_ops_rehearsal.py pins that it exists in this tree).
PYX_NEW_FORM_MARKER="${PYX_NEW_FORM_MARKER:-src/pyexchangeserver/store/accessor.py}"
writes_new_form() {  # writes_new_form <commit>
  git_app cat-file -e "$1:$PYX_NEW_FORM_MARKER" 2>/dev/null
}

# What a deploy changes for the way back, in one paragraph, for the dry run and for the summary of a real deploy: said only
# when the target code writes the new form and the code the database has had so far does not.
print_way_back_change() {  # print_way_back_change <prefix> <previous sha> <target sha>
  printf '%s way back: %s writes message bodies and files as rows of the blob store (the new form), which %s, the code the database has had until now, cannot read. After this deploy a code rollback runs `pyexchange-admin unshare-blobs` first, with the service stopped (docs/operations.md, Rolling back across the blob store); pyx-rollback counts those rows and asks before it goes back across them.\n' \
    "$1" "${3:0:10}" "${2:0:10}"
}

# <target sha> is given when the code is ALREADY back (a failed deploy whose new release served for a while): the release
# that wrote the rows is then no longer checked out, and `unshare-blobs` is its command, not the older one's.
print_new_form_warning() {  # print_new_form_warning <the counts line> [<sha of the release that wrote them>]
  local c="$1" wrote="${2:-}"
  if [[ -n "$wrote" ]]; then
    cat <<WARN >&2

WARNING: the database holds $(plan_field "$c" total) rows in the blob store's new form ($(plan_field "$c" items) items, $(plan_field "$c" attachments) attachments, $(plan_field "$c" outbound) queued sends).
The release the code was just put back on reads such a row as having no message (and its CopyItem would copy none).
The release that wrote them (${wrote:0:10}) is no longer checked out, and \`unshare-blobs\` is its command, so put it
there for a moment, with the service stopped:

  systemctl stop $PYX_SERVICE
  cd $PYX_APP_DIR && git checkout --detach ${wrote:0:10} && uv sync --frozen
  .venv/bin/pyexchange-admin unshare-blobs                       # --dry-run first shows what it will do
  pyx-rollback                                                   # puts the code back, restarts the service, smoke-tests

or restore the pre-deploy database copy instead (it loses what arrived since). docs/operations.md, Rolling back across the blob store.
WARN
    return 0
  fi
  cat <<WARN >&2

WARNING: the database holds $(plan_field "$c" total) rows in the blob store's new form ($(plan_field "$c" items) items, $(plan_field "$c" attachments) attachments, $(plan_field "$c" outbound) queued sends).
The release the code goes back to reads such a row as having no message (and its CopyItem would copy none),
so the code does not go back across them as it is. Give them their old form back first, with the release
that wrote them still installed and the service stopped:

  systemctl stop $PYX_SERVICE
  cd $PYX_APP_DIR && .venv/bin/pyexchange-admin unshare-blobs     # --dry-run first shows what it will do
  pyx-rollback                                                   # restarts the service on the older code

or restore the pre-deploy database copy instead (it loses what arrived since). docs/operations.md, Rolling back across the blob store.
WARN
}

# A deploy whose target does not write the blob store's new form, onto a database that holds rows in it: the code goes BACK
# across them by pyx-deploy instead of pyx-rollback. The target reads such a row as having no message, so the way back is
# pyx-rollback's: the rows are given their old form first (`unshare-blobs`, a command of the release that wrote them, with
# the service stopped), then `pyx-rollback <commit>` counts them again and asks. This is what the real deploy refuses with,
# what the dry run prints, and what --force goes past.
print_deploy_across_new_form() {  # print_deploy_across_new_form <the counts line> <target sha>
  local c="$1" target="$2"
  cat <<WARN >&2

WARNING: the database holds $(plan_field "$c" total) rows in the blob store's new form ($(plan_field "$c" items) items, $(plan_field "$c" attachments) attachments, $(plan_field "$c" outbound) queued sends).
The code to be deployed (${target:0:10}) does not write that form and reads such a row as having no message (and its
CopyItem would copy none). Deploying it goes back across them, and the way back is pyx-rollback's, not pyx-deploy's:
give the rows their old form first, with the release that wrote them still installed and the service stopped, then go back:

  systemctl stop $PYX_SERVICE
  cd $PYX_APP_DIR && .venv/bin/pyexchange-admin unshare-blobs     # --dry-run first shows what it will do
  pyx-rollback ${target:0:10}                                   # counts them again, asks, restarts the service on that code

or restore the pre-deploy database copy instead (it loses what arrived since). pyx-deploy --force deploys across the
rows anyway. docs/operations.md, Rolling back across the blob store.
WARN
}

# Put the code back at <sha> (on <branch> if it was a branch), refresh dependencies, restart, smoke.
# Returns 0 only when the service is healthy again. Never touches the database.
# Third argument "norestart": the service was never restarted on the new code (the migration failed), so
# only put the files and dependencies back and smoke-test the still-running old process.
rollback_code() {
  local sha="$1" branch="${2:-}" restart="${3:-restart}"
  # Recovery is not interruptible: an SSH drop or a tool timeout (SIGHUP/INT/TERM) halfway through would leave the
  # checkout on one commit and the service on another. Ignored signals are inherited by uv, systemctl and the
  # smoke test, so the whole of it runs to the end; only SIGKILL stops it.
  trap '' HUP INT TERM
  say "rolling the code back to ${sha:0:10}${branch:+ (branch $branch)}"
  if [[ -n "$branch" ]]; then
    git_app checkout --quiet "$branch" 2>&1 || git_app checkout --quiet -B "$branch" "$sha" || return 1
    git_app reset --hard --quiet "$sha" || return 1
  else
    git_app checkout --quiet --detach "$sha" || return 1
  fi
  sync_deps || { say "uv sync failed during rollback" >&2; return 1; }
  if [[ "$restart" == restart ]]; then
    restart_service || { say "service did not come back after rollback" >&2; return 1; }
  fi
  smoke
}

print_db_restore_hint() {  # print_db_restore_hint <backup file>
  local backup="$1" db owner
  db="$(pyx dbbackup --print-db-path --env-file "$PYX_ENV_FILE" --dest-dir "$PYX_BACKUP_DIR" 2>/dev/null)" || db="<database file>"
  owner="$(stat -c %U "$db" 2>/dev/null)" || owner=pyexchange   # the account that runs the server
  cat <<HINT

The database was NOT touched by the rollback. Only if the DATA itself is damaged, restore the
pre-deploy copy ($backup):

  systemctl stop $PYX_SERVICE litestream
  cp "$backup" "$db" && rm -f "$db-wal" "$db-shm"   # no -p: the file keeps its owner ($owner) and mode (a root-owned copy cannot be opened by the server)
  pyx-litestream reset "$db"          # local Litestream state only; the next sync writes a full snapshot
  systemctl start litestream $PYX_SERVICE
  # then, for EVERY mailbox (this rolled the change counters back); the CLI reads no env file of its own,
  # so load the server's, and run as the account that owns the database:
  runuser -u $owner -- bash -c 'set -a; . $PYX_ENV_FILE; set +a; cd $PYX_APP_DIR && .venv/bin/pyexchange-admin reset-sync --all'
HINT
}
