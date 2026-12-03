"""The deploy record: what ran last and what to roll back to.

    python -m pyxops.deploystate start  --previous SHA [--previous-branch B] --target REF
                                        --target-sha SHA --backup PATH
    python -m pyxops.deploystate finish --result ok|rolled-back|rollback-failed [--note TEXT]
    python -m pyxops.deploystate show   [--field previous_sha]

``last_deploy.json`` (in ``/var/lib/pyx-deploy``) is what ``rollback.sh`` defaults to;
``history.log`` is an append-only one-line-per-event trail. ``--note`` records why a deploy did not
end ``ok`` (the failure, or the signal that interrupted it and the stage it hit) in the record.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime

from .common import Settings, atomic_write_json, read_json


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def main(argv: list[str] | None = None) -> int:
    settings = Settings.from_env()
    path = settings.deploy_state_dir / "last_deploy.json"
    history = settings.deploy_state_dir / "history.log"
    parser = argparse.ArgumentParser(prog="pyxops.deploystate")
    sub = parser.add_subparsers(dest="cmd", required=True)
    start = sub.add_parser("start")
    start.add_argument("--previous", required=True)
    start.add_argument("--previous-branch", default="")
    start.add_argument("--target", required=True)
    start.add_argument("--target-sha", required=True)
    start.add_argument("--backup", default="")
    finish = sub.add_parser("finish")
    finish.add_argument("--result", required=True, choices=["ok", "rolled-back", "rollback-failed"])
    finish.add_argument("--note", default="")
    show = sub.add_parser("show")
    show.add_argument("--field", default="")
    args = parser.parse_args(argv)
    if args.cmd == "start":
        record = {
            "started": _now(),
            "previous_sha": args.previous,
            "previous_branch": args.previous_branch,
            "target": args.target,
            "target_sha": args.target_sha,
            "db_backup": args.backup,
            "result": "in-progress",
        }
        atomic_write_json(path, record)
        _append(
            history,
            f"{_now()} deploy start {args.previous[:10]} -> {args.target_sha[:10]} ({args.target})",
        )
        return 0
    record = read_json(path)
    if args.cmd == "finish":
        if not isinstance(record, dict):
            return 1
        record["result"] = args.result
        record["finished"] = _now()
        if args.note:
            record["note"] = args.note[:300]
        atomic_write_json(path, record)
        _append(
            history,
            f"{_now()} deploy {args.result} {str(record.get('target_sha', ''))[:10]}"
            + (f" ({args.note[:120]})" if args.note else ""),
        )
        return 0
    if not isinstance(record, dict):
        return 1
    if args.field:
        print(record.get(args.field, ""))
    else:
        for k, v in record.items():
            print(f"{k}: {v}")
    return 0


def _append(path, line: str) -> None:  # noqa: ANN001
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
