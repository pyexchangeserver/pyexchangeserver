"""Fakes shared by the ops tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pyxops.s3 import ObjectInfo, ObjectList, S3Error


class FakeBucket:
    """An in-memory stand-in for :class:`pyxops.s3.Bucket` (same methods, no network)."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}
        self.deleted: list[str] = []
        self.fail_put = False
        self.corrupt_after_put = False
        self.unencrypted = False  # simulate a bucket that serves objects without the key

    def put_file(self, key: str, path: Path, metadata: dict[str, str] | None = None) -> None:
        if self.fail_put:
            raise S3Error(f"put {key}: simulated failure")
        data = path.read_bytes()
        if self.corrupt_after_put:
            data = data + b"x"  # the stored object differs from what was sent
        self.objects[key] = (data, dict(metadata or {}))

    def head(self, key: str) -> dict[str, Any] | None:
        if key not in self.objects:
            return None
        data, meta = self.objects[key]
        return {"ContentLength": len(data), "Metadata": dict(meta)}

    def get_file(self, key: str, dest: Path) -> int:
        if key not in self.objects:
            raise S3Error(f"get {key}: NoSuchKey")
        dest.write_bytes(self.objects[key][0])
        return len(self.objects[key][0])

    def list(self, prefix: str, limit: int | None = None) -> ObjectList:
        found = [
            ObjectInfo(k, len(v[0]), datetime(2026, 1, 1, tzinfo=UTC))
            for k, v in sorted(self.objects.items())
            if k.startswith(prefix)
        ]
        return found if limit is None else found[:limit]

    def readable_without_key(self, key: str) -> bool:
        return self.unencrypted

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)
        self.deleted.append(key)
