#!/usr/bin/env bash
# deploy.sh [--dry-run] [--merge | --checkout] [--no-db-backup] [--force] <ref>
#
# Bring the live checkout to <ref> (a branch, tag or commit already in the repo), restart the server,
# prove it works, and put the old code back by itself if it does not. Installed as /usr/local/sbin/pyx-deploy.
#
#   default      <ref> must be a fast-forward of the checked-out branch (the normal case after the
#                bundle was merged to main in the repo).
#   --merge      allow a merge commit (git merge --no-edit <ref>); aborted cleanly on conflict.
#   --checkout   detached checkout of <ref> (roll FORWARD/sideways to any commit; no branch change).
#   --dry-run    run only the read-only checks, print every step that would run, change nothing.
#   --no-db-backup   skip the pre-deploy database copy (never do this for a schema change).
#   --force      deploy code that does not read the blob store's new form onto a database that holds rows in it (below).
#
# Steps: refuse a dirty work tree -> resolve <ref> -> consistent database copy to $PYX_BACKUP_DIR (backup
# API, mode 0600, integrity-checked) -> record the previous commit -> quiet the monitor -> move the
# code -> uv sync --frozen -> database migration (alembic upgrade head, only if the revision differs; the
# OLD code still serves meanwhile) -> restart -> smoke (EWS 405 / EAS OPTIONS 200 over IPv4 and IPv6,
# check-folders). Smoke fails -> the CODE is rolled back to the previous commit, restarted and
# smoke-tested again, and an ntfy alert says so. A failed migration stops BEFORE the restart: the code is
# put back, the running (old) process is smoke-tested, the alert goes out. The DATABASE is never restored
# or downgraded automatically: the exact commands are printed instead. Because the old code serves while
# the migration runs, migrations must be additive and backward compatible with the previous release
# (docs/operations.md, Upgrading and rolling back); anything else is deployed in two steps.
#
# What a deploy changes for the way back is said in the dry run and again in the summary of the real one: when the target
# code writes the blob store's new form and the code the database has had so far does not,
# a code rollback afterwards runs `pyexchange-admin unshare-blobs` first (docs/operations.md, Rolling back across the blob store); pyx-rollback counts the
# rows and asks. A deploy whose target does not change that says nothing.
#
# The other direction is refused: a target that does NOT write the new form (an older commit by --checkout, or any code
# without the accessor) onto a database that holds rows in it reads such a row as having no message, so deploying it
# goes back across them and the way back is pyx-rollback's, not this script's: `pyexchange-admin unshare-blobs` first,
# then `pyx-rollback <commit>`, which counts them and asks (docs/operations.md, Rolling back across the blob store). The deploy says so and exits 1
# before anything changes (the dry run says the same, and exits 1 too); --force deploys across the rows anyway. A count
# that cannot be made is said and does not refuse.
#
# One at a time: pyx-deploy and pyx-rollback share a flock (PYX_LOCK_FILE, /run/pyx-deploy.lock); a second
# one is refused (exit 1). SIGHUP/SIGINT/SIGTERM after the deploy record exists (an SSH drop, a tool timeout) are
# handled like a failure: the code is put back (restarting the old code if the service had been restarted), the
# record and the maintenance window are closed and an urgent ntfy names the stage. Run it detached anyway
# (docs/operations.md, Upgrading and rolling back):
#   `systemd-run --unit=pyx-deploy-$(date +%s) --pipe --wait --collect --setenv=HOME="$HOME" pyx-deploy <ref>`
# (without HOME, git in the unit cannot read ~/.config/git/ignore and refuses the ignored .claude/ as "not clean").
#
# Exit codes: 0 deployed | 1 refused or failed before anything changed | 2 deploy failed (or was interrupted),
# rolled back, service healthy on the previous code | 3 deploy failed AND the rollback failed (needs a human).
#
# The whole body is a function and the last line exits: the script file lives in a checkout this very
# script switches, and bash must not read a half-replaced file.

# What the signal handler and the failure tail need, set once the deploy record exists. _D_STAGE says how far
# the deploy got: prep | move | deps | migrate | restart | smoke | recover | finished.
_D_PREV="" _D_PREV_BRANCH="" _D_TARGET="" _D_BACKUP="" _D_STAGE=prep

# _deploy_fail <what failed> <restart|norestart> <failed|interrupted>: put the code back, close the record and the
# maintenance window, alert, and exit 2 (healthy on the previous code) or 3 (the rollback failed too).
_deploy_fail() {
  local failed="$1" restart="$2" kind="$3" prio=high word=FAILED at="$_D_STAGE"
  [[ $kind == interrupted ]] && { prio=urgent; word=INTERRUPTED; }
  _D_STAGE=recover
  trap '' HUP INT TERM   # once recovery starts nothing but SIGKILL may stop it (rollback_code does the same)
  say "DEPLOY ${word}: $failed -- rolling the code back" >&2
  if rollback_code "$_D_PREV" "$_D_PREV_BRANCH" "$restart"; then
    pyx deploystate finish --result rolled-back --note="$failed"
    maintenance_off
    notify "$prio" "[pyx] deploy of ${_D_TARGET:0:7} ${word}, rolled back" \
      "$failed. Code is back on ${_D_PREV:0:7} and the smoke test passes. DB backup: $_D_BACKUP"
    say "ROLLED BACK to ${_D_PREV:0:10}; the service is healthy on the previous code." >&2
    if [[ $at == migrate ]]; then
      say "A migration is transactional per revision in SQLite: the database is at the last revision that completed (see the 'migrate:' lines above), never half of one." >&2
    fi
    print_db_restore_hint "$_D_BACKUP" >&2
    warn_if_db_ahead "$_D_PREV" "$_D_TARGET"
    # the new release may have run long enough to write rows the previous one cannot read; the code is already back,
    # so the warning names the release that wrote them (it is the one whose unshare-blobs has to run)
    local nf; nf="$(new_form_counts)"
    note_if_uncounted "$nf"
    [[ "$(plan_field "$nf" total)" =~ ^[1-9][0-9]*$ ]] && print_new_form_warning "$nf" "$_D_TARGET"
    return 2
  fi
  pyx deploystate finish --result rollback-failed --note="$failed"
  maintenance_off
  notify urgent "[pyx] DEPLOY AND ROLLBACK FAILED" \
    "$failed; rolling back to ${_D_PREV:0:7} also failed. The server may be down. DB backup: $_D_BACKUP"
  say "ROLLBACK FAILED -- the server needs a human. Previous commit ${_D_PREV:0:10}, DB copy $_D_BACKUP" >&2
  print_db_restore_hint "$_D_BACKUP" >&2
  return 3
}

# trap HUP INT TERM, installed once the deploy record exists. bash runs a trap between commands, so a signal sent
# to the script alone waits for the step in progress (an Alembic migration finishes, whole); one sent to the whole
# process group (a tty hangup, a tool killing its children) also ends that step, and the transactions make that safe.
# By stage: before the restart the old process is still the one serving, so only the code goes back; from the restart
# on the old code is restarted too.
_deploy_interrupted() {
  local sig="$1" stage="$_D_STAGE" restart=restart
  trap '' HUP INT TERM
  case "$stage" in
    recover|finished) return 0 ;;   # recovery / the success tail run to the end
    prep) restart=norestart ;;
    move) git_app merge --abort >/dev/null 2>&1; restart=norestart ;;
    deps|migrate) restart=norestart ;;
  esac
  local msg="interrupted by SIG${sig} during the ${stage} stage"
  say "$msg (deploy of ${_D_TARGET:0:10}; previous commit ${_D_PREV:0:10})" >&2
  _deploy_fail "$msg" "$restart" interrupted
  exit $?
}

_deploy_main() {
  set -uo pipefail
  # shellcheck source=lib.sh
  source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/lib.sh"

  local mode=ff backup=1 force=0 ref=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run) DRY=1 ;;
      --merge) mode=merge ;;
      --checkout) mode=checkout ;;
      --no-db-backup) backup=0 ;;
      --force) force=1 ;;
      -h|--help) sed -n '2,48p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; return 0 ;;
      -*) die "unknown option $1" ;;
      *) [[ -z "$ref" ]] || die "only one <ref> please"; ref="$1" ;;
    esac
    shift
  done
  [[ -n "$ref" ]] || die "usage: deploy.sh [--dry-run] [--merge | --checkout] [--no-db-backup] [--force] <ref>"
  [[ $DRY -eq 1 ]] || require_root
  acquire_lock "pyx-deploy ${ref}"

  [[ -d "$PYX_APP_DIR/.git" || -f "$PYX_APP_DIR/.git" ]] || die "$PYX_APP_DIR is not a git checkout"
  require_clean_tree
  local target prev prev_branch
  target="$(git_app rev-parse --verify --quiet "${ref}^{commit}")" || die "unknown ref '$ref' (fetch it into $PYX_APP_DIR first)"
  prev="$(git_app rev-parse HEAD)" || die "cannot read HEAD"
  prev_branch="$(git_app symbolic-ref --quiet --short HEAD || true)"

  local action
  if [[ "$target" == "$prev" ]]; then
    action="redeploy (already at ${target:0:10}: no code change, dependencies + restart + smoke only)"
  elif [[ $mode == checkout ]]; then
    action="detached checkout of ${target:0:10}"
  elif git_app merge-base --is-ancestor "$prev" "$target"; then
    action="fast-forward ${prev_branch:-HEAD} ${prev:0:10} -> ${target:0:10}"
  elif [[ $mode == merge ]]; then
    action="merge ${target:0:10} into ${prev_branch:-HEAD} (merge commit)"
  elif git_app merge-base --is-ancestor "$target" "$prev"; then
    die "'$ref' (${target:0:10}) is OLDER than the checked-out commit (${prev:0:10}); to go back use: pyx-rollback ${target:0:10}  (or --checkout to detach on it)"
  else
    die "'$ref' (${target:0:10}) is not a fast-forward of ${prev_branch:-HEAD} (${prev:0:10}); use --merge to merge it or --checkout to switch to it"
  fi
  say "deploy: $action"
  say "         previous commit ${prev:0:10}${prev_branch:+ on $prev_branch}; rollback target recorded"
  # Does this deploy go BACK across the blob store's new form? The target does not write it and the database holds rows in
  # it: the target reads such a row as having no message, so this is a rollback by another name, and rollback's road is the
  # one to take (unshare-blobs, then pyx-rollback, which counts and asks). Refused before anything changes; --force goes on.
  # A count that cannot be made is said and does not refuse. A target that writes the form is not asked about at all.
  if ! writes_new_form "$target"; then
    local nf; nf="$(new_form_counts)"
    note_if_uncounted "$nf"
    if [[ "$(plan_field "$nf" total)" =~ ^[1-9][0-9]*$ ]]; then
      print_deploy_across_new_form "$nf" "$target"
      if [[ $force -eq 1 ]]; then
        if [[ $DRY -eq 1 ]]; then say "[dry-run] --force: the real deploy would go on across them"
        else say "--force: deploying across them"; fi
      elif [[ $DRY -eq 1 ]]; then
        die "[dry-run] the real deploy would refuse: ${target:0:10} cannot read $(plan_field "$nf" total) rows in the blob store's new form; nothing was changed (unshare-blobs, then pyx-rollback ${target:0:10}; or --force to deploy across them)"
      else
        die "refused: ${target:0:10} cannot read the $(plan_field "$nf" total) rows in the blob store's new form that the database holds; nothing was changed (unshare-blobs, then pyx-rollback ${target:0:10}; or --force to deploy across them)"
      fi
    fi
  fi
  # Does this deploy change the way back? (The target writes the blob store's new form and the code the database has had
  # until now does not: after it, a code rollback runs unshare-blobs first.)
  local way_back=0
  if [[ "$target" != "$prev" ]] && writes_new_form "$target" && ! writes_new_form "$prev"; then way_back=1; fi

  local db_backup="(skipped)"
  if [[ $backup -eq 1 ]]; then
    if [[ $DRY -eq 1 ]]; then
      db_backup="$PYX_BACKUP_DIR/pyexchange-$(date -u +%Y%m%d)-pre-${target:0:7}.db"
      say "[dry-run] would: copy the database with the backup API to $db_backup (mode 0600, integrity_check)"
    else
      say "backing up the database (backup API, integrity-checked)"
      db_backup="$(pyx dbbackup --env-file "$PYX_ENV_FILE" --dest-dir "$PYX_BACKUP_DIR" --label "pre-${target:0:7}")" \
        || die "pre-deploy database backup failed -- nothing was changed"
      say "database copy: $db_backup"
    fi
  fi

  if [[ $DRY -eq 1 ]]; then
    local mplan mstate
    mplan="$(migrate_plan "$target")"; mstate="$(plan_field "$mplan" state)"
    case "$mstate" in
      pending) say "[dry-run] would: alembic upgrade $(plan_field "$mplan" current) -> $(plan_field "$mplan" head) (before the restart; on failure: code back, no restart, ntfy, exit 2)" ;;
      current) say "[dry-run] no migration (database already at $(plan_field "$mplan" head))" ;;
      ahead) say "[dry-run] no migration (the database, at $(plan_field "$mplan" current), is newer than the target code; it will not be downgraded)" ;;
      diverged) say "[dry-run] WARNING: the database (at $(plan_field "$mplan" current)) has DIVERGED from the target code (head $(plan_field "$mplan" head)): its revision is not in that history and the code has revisions it lacks; the real deploy would refuse at the migration step, roll the code back and alert (exit 2)" ;;
      *) say "[dry-run] WARNING: migration state '$mstate' (database $(plan_field "$mplan" current), head $(plan_field "$mplan" head)): the real deploy would fail at the migration step and roll back" ;;
    esac
    [[ $way_back -eq 1 ]] && print_way_back_change "$(date -u +%H:%M:%SZ) [dry-run] NOTE:" "$prev" "$target"
    say "[dry-run] would: record the deploy (previous ${prev:0:10}), open a ${PYX_MAINTENANCE_MINUTES}-minute monitor maintenance window"
    say "[dry-run] would: $action"
    say "[dry-run] would: uv sync --frozen"
    say "[dry-run] would: systemctl restart $PYX_SERVICE and wait up to ${PYX_START_TIMEOUT}s for 'active'"
    say "[dry-run] would: smoke (EWS 405, EAS OPTIONS 200 over IPv4 + IPv6, check-folders)"
    say "[dry-run] on smoke failure would: git back to ${prev:0:10}, uv sync, restart, smoke, ntfy alert (exit 2)"
    say "[dry-run] nothing was changed"
    return 0
  fi

  pyx deploystate start --previous "$prev" --previous-branch "$prev_branch" --target "$ref" --target-sha "$target" --backup "$db_backup" \
    || die "cannot write the deploy record in $PYX_DEPLOY_STATE_DIR"
  _D_PREV="$prev" _D_PREV_BRANCH="$prev_branch" _D_TARGET="$target" _D_BACKUP="$db_backup" _D_STAGE=prep
  trap '_deploy_interrupted HUP' HUP
  trap '_deploy_interrupted INT' INT
  trap '_deploy_interrupted TERM' TERM
  maintenance_on "deploy ${target:0:7}"

  local failed=""
  _D_STAGE=move
  case "$action" in
    redeploy*) ;;
    "detached checkout"*) git_app checkout --quiet --detach "$target" || failed="git checkout failed" ;;
    fast-forward*) git_app merge --ff-only --quiet "$target" || failed="git fast-forward failed" ;;
    merge*)
      if ! git_app merge --no-edit --quiet "$target"; then
        git_app merge --abort >/dev/null 2>&1 || true
        pyx deploystate finish --result ok >/dev/null 2>&1 || true
        maintenance_off
        die "merge of $ref conflicted and was aborted; the checkout and the running service are unchanged"
      fi ;;
  esac
  if [[ -z "$failed" ]]; then _D_STAGE=deps; sync_deps || failed="uv sync --frozen failed"; fi
  local restart=restart migrated
  if [[ -z "$failed" ]]; then
    _D_STAGE=migrate
    migrate_upgrade; migrated=$?
    case $migrated in
      0) ;;
      3) failed="database migration refused: the database is at a revision outside the new code's migration history (diverged; the service was NOT restarted; it is still running the old code)"; restart=norestart ;;
      *) failed="database migration failed (the service was NOT restarted; it is still running the old code)"; restart=norestart ;;
    esac
  fi
  if [[ -z "$failed" ]]; then
    _D_STAGE=restart
    restart_service || failed="the service did not become active within ${PYX_START_TIMEOUT}s"
  fi
  if [[ -z "$failed" ]]; then _D_STAGE=smoke; smoke || failed="smoke test failed"; fi

  if [[ -z "$failed" ]]; then
    _D_STAGE=finished
    trap '' HUP INT TERM   # the success tail (record, maintenance window, alert) runs to the end
    pyx deploystate finish --result ok
    maintenance_off
    say "DEPLOYED ${target:0:10} ($(git_app log -1 --format=%s | cut -c1-70))"
    say "to undo: pyx-rollback    (previous commit ${prev:0:10}; the database is not touched)"
    local way_note=""
    if [[ $way_back -eq 1 ]]; then
      print_way_back_change "$(date -u +%H:%M:%SZ) NOTE:" "$prev" "$target"
      way_note=" The release writes the blob store's new form: a code rollback runs unshare-blobs first (docs/operations.md, Rolling back across the blob store)."
    fi
    notify low "[pyx] deployed ${target:0:7}" "Deploy ok: ${prev:0:7} -> ${target:0:7}. Smoke test passed.${way_note}"
    return 0
  fi

  _deploy_fail "$failed" "$restart" failed
}

_deploy_main "$@"; exit $?
