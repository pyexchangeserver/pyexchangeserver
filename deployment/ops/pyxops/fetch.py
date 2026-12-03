"""Disaster recovery helper: list and download config bundles from the encrypted bucket.

    python -m pyxops.fetch list
    python -m pyxops.fetch bundle [--date YYYY-MM-DD] [--out config-bundle.tar.gz]

On a brand-new box nothing from ``/etc/pyexchangeserver`` exists yet, so this needs only the two
things the owner holds -- the S3 access key pair and ``ssec.key`` -- placed under
``/etc/pyexchangeserver/backup/`` as ``s3.env`` and ``ssec.key`` (see docs/operations.md, "Disaster
recovery"). The download is verified (manifest checksums, required files, no ``ssec.key``) before
it is reported usable; extracting is then ``tar -xzf <file> -C /`` by hand, deliberately not
done here.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

from . import bundle
from .common import Redactor, Settings, load_secrets
from .retention import parse_bundle_key
from .s3 import BucketAPI, S3Error, make_bucket


def list_bundles(settings: Settings, bucket: BucketAPI) -> list[tuple[date, str, int]]:
    found = []
    for obj in bucket.list(settings.config_prefix):
        day = parse_bundle_key(obj.key, settings.config_prefix)
        if day is not None:
            found.append((day, obj.key, obj.size))
    return sorted(found)


def fetch_bundle(
    settings: Settings, bucket: BucketAPI, out: Path, day: date | None = None
) -> tuple[str, list[str]]:
    """Download the bundle of ``day`` (default: the newest) to ``out`` and verify it.
    Returns ``(key, problems)``; an empty problem list means a usable restore point."""
    bundles = list_bundles(settings, bucket)
    if not bundles:
        raise S3Error(f"no config bundle under {settings.config_prefix}")
    if day is None:
        _day, key, _size = bundles[-1]
    else:
        match = [b for b in bundles if b[0] == day]
        if not match:
            raise S3Error(f"no bundle for {day} (have {bundles[0][0]} .. {bundles[-1][0]})")
        key = match[0][1]
    out.parent.mkdir(parents=True, exist_ok=True)
    bucket.get_file(key, out)
    out.chmod(0o600)
    return key, bundle.verify_bundle(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pyxops.fetch")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    b = sub.add_parser("bundle")
    b.add_argument("--date", type=date.fromisoformat)
    b.add_argument("--out", type=Path, default=Path("config-bundle.tar.gz"))
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    secrets = load_secrets(settings)
    redact = Redactor(secrets.values())
    try:
        bucket = make_bucket(secrets)
        if args.cmd == "list":
            for day, key, size in list_bundles(settings, bucket):
                print(f"{day}  {size:>9} bytes  {key}")
            return 0
        key, problems = fetch_bundle(settings, bucket, args.out, args.date)
    except S3Error as exc:
        print(redact(f"error: {exc}"), file=sys.stderr)
        return 1
    print(f"downloaded {key} -> {args.out}")
    if problems:
        print("VERIFICATION FAILED:", *problems, sep="\n  ", file=sys.stderr)
        return 1
    print("verified. To restore the files: tar -xzf", args.out, "-C /   (see docs/operations.md)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
