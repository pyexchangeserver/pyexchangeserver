#!/usr/bin/env bash
# rollback.sh [--dry-run] [--force] [<commit>]
#
# Put the CODE back on <commit>, or (no argument) on the commit that was checked out before the last
# deploy (read from /var/lib/pyx-deploy/last_deploy.json), then uv sync --frozen, restart and smoke-test.
# Installed as /usr/local/sbin/pyx-rollback. The database is never touched: if the data itself needs
# going back, restore it deliberately (docs/operations.md, "Restoring"), then use reset-sync. When the
# database is at a NEWER migration than <commit> it says so and prints how a human would downgrade it
# (usually unnecessary: migrations are additive, older code ignores the new columns). Never automatic.
# A <commit> whose own migrations the database has never had (a roll FORWARD) is refused: use pyx-deploy.
# Shares the pyx-deploy lock (a second one is refused) and, once started, ignores SIGHUP/INT/TERM so that an SSH
# drop cannot leave the checkout on one commit and the service on another.
#
# When the database holds rows in the blob store's new form (counted read-only), the older code reads them as
# having no message: it warns, names `pyexchange-admin unshare-blobs`, and asks for a "yes" on its standard input
# before it changes anything -- unless --force (an unattended rollback, or one to a release that reads both
# forms). No answer is no. --dry-run prints the warning and asks nothing. A count that cannot be made (the installed
# tooling is older than the checkout, the database cannot be read) is said, not read as "none"; it stops nothing.
#
# Exit codes: 0 rolled back and healthy | 1 refused (dirty tree, unknown commit, no record, locked, a roll
# forward, new-form rows not confirmed) | 3 the rollback itself failed (needs a human).

_rollback_main() {
  set -uo pipefail
  # shellcheck source=lib.sh
  source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/lib.sh"

  local want="" force=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run) DRY=1 ;;
      --force) force=1 ;;
      -h|--help) sed -n '2,21p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; return 0 ;;
      -*) die "unknown option $1" ;;
      *) [[ -z "$want" ]] || die "only one <commit> please"; want="$1" ;;
    esac
    shift
  done
  [[ $DRY -eq 1 ]] || require_root
  acquire_lock "pyx-rollback ${want:-(previous commit)}"
  [[ -d "$PYX_APP_DIR/.git" || -f "$PYX_APP_DIR/.git" ]] || die "$PYX_APP_DIR is not a git checkout"
  require_clean_tree

  local sha branch="" how
  if [[ -n "$want" ]]; then
    sha="$(git_app rev-parse --verify --quiet "${want}^{commit}")" || die "unknown commit '$want'"
  else
    sha="$(pyx deploystate show --field previous_sha 2>/dev/null)" || sha=""
    [[ -n "$sha" ]] || die "no deploy record in $PYX_DEPLOY_STATE_DIR: name the commit to roll back to"
    branch="$(pyx deploystate show --field previous_branch 2>/dev/null || true)"
    sha="$(git_app rev-parse --verify --quiet "${sha}^{commit}")" || die "the recorded previous commit is not in the repo"
  fi
  local cur
  cur="$(git_app rev-parse HEAD)"
  if [[ -z "$branch" && -n "$want" ]]; then
    # a named commit: stay on the current branch if the commit is one of its ancestors, else detach
    branch="$(git_app symbolic-ref --quiet --short HEAD || true)"
    if [[ -n "$branch" ]] && ! git_app merge-base --is-ancestor "$sha" "$cur"; then branch=""; fi
  fi
  # A commit NEWER than the database is not a rollback: its migrations were never applied, and this script never
  # migrates (the code would run against a schema it does not match). pyx-deploy does that, before the restart.
  local mplan
  mplan="$(migrate_plan "$sha")"
  if [[ "$(plan_field "$mplan" state)" == pending ]]; then
    die "${sha:0:10} is not older than the database: its migrations (head $(plan_field "$mplan" head)) were never applied (the database is at $(plan_field "$mplan" current)), so this would roll FORWARD without migrating. Use: pyx-deploy --checkout ${sha:0:10}"
  fi
  # Rows in the blob store's new form are not read by the older code: say so, and ask, before anything changes.
  local nf; nf="$(new_form_counts)"
  note_if_uncounted "$nf"
  if [[ "$(plan_field "$nf" total)" =~ ^[1-9][0-9]*$ ]]; then
    print_new_form_warning "$nf"
    if [[ $DRY -eq 1 ]]; then
      say "[dry-run] a real rollback would ask for a confirmation here (or take --force)"
    elif [[ $force -eq 1 ]]; then
      say "--force: rolling the code back across them"
    else
      local answer=""
      read -r -p "Roll the code back across them anyway? Type yes to go on: " answer || true
      case "${answer,,}" in
        y|yes) ;;
        *) die "not confirmed: nothing was changed (unshare-blobs first, or --force)" ;;
      esac
    fi
  fi
  say "rollback: ${cur:0:10} -> ${sha:0:10}${branch:+ (on branch $branch)}"
  if [[ $DRY -eq 1 ]]; then
    if [[ -n "$branch" ]]; then how="move branch $branch back to"; else how="check out (detached)"; fi
    say "[dry-run] would: $how ${sha:0:10}, uv sync --frozen, restart $PYX_SERVICE, smoke, ntfy"
    say "[dry-run] the database is not touched. Nothing was changed."
    warn_if_db_ahead "$sha" "$cur"
    return 0
  fi
  warn_if_db_ahead "$sha" "$cur"
  trap '' HUP INT TERM   # from here on the rollback runs to the end (rollback_code ignores them too)
  maintenance_on "rollback ${sha:0:7}"
  if rollback_code "$sha" "$branch"; then
    maintenance_off
    pyx deploystate finish --result rolled-back >/dev/null 2>&1 || true
    notify default "[pyx] rolled back to ${sha:0:7}" "Manual rollback ${cur:0:7} -> ${sha:0:7}. Smoke test passed."
    say "ROLLED BACK to ${sha:0:10}; the service is healthy."
    return 0
  fi
  maintenance_off
  notify urgent "[pyx] ROLLBACK FAILED" "Rolling back ${cur:0:7} -> ${sha:0:7} failed. The server may be down."
  say "ROLLBACK FAILED -- the server needs a human." >&2
  return 3
}

_rollback_main "$@"; exit $?
