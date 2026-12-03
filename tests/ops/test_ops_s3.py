"""``pyxops.s3.Bucket.get_file`` against a fake client: where the download is written."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pyxops.s3 import Bucket, S3Error

KEY = "pyexchange/config/2026-10-23.tar.gz"


class Body:
    """What boto3 returns as ``Body``: the object, a chunk at a time."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    def iter_chunks(self, size: int) -> Iterator[bytes]:
        for start in range(0, len(self._data), size):
            yield self._data[start : start + size]


def bucket_serving(data: bytes) -> Bucket:
    client: Any = SimpleNamespace(get_object=lambda **_kw: {"Body": Body(data)})
    return Bucket(client, "bucket", b"k" * 32)


def test_a_new_file_is_owner_only_whatever_the_umask(tmp_path: Path) -> None:
    dest = tmp_path / "restored.bin"
    previous = os.umask(0)
    try:
        assert bucket_serving(b"x" * 100).get_file(KEY, dest) == 100
    finally:
        os.umask(previous)
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


def test_an_existing_file_is_replaced_not_appended_to(tmp_path: Path) -> None:
    dest = tmp_path / "restored.bin"
    dest.write_bytes(b"an older download, longer than the new one")
    assert bucket_serving(b"new").get_file(KEY, dest) == 3
    assert dest.read_bytes() == b"new"


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="no O_NOFOLLOW on this platform")
def test_a_symlink_at_the_destination_is_refused_not_followed(tmp_path: Path) -> None:
    """The download must not be written through a link planted at the documented path."""
    target = tmp_path / "target"
    target.write_text("untouched", encoding="utf-8")
    dest = tmp_path / "config-bundle.tar.gz"
    dest.symlink_to(target)
    with pytest.raises(S3Error):
        bucket_serving(b"SECRET-BUNDLE-BYTES").get_file(KEY, dest)
    assert target.read_text(encoding="utf-8") == "untouched"
    assert dest.is_symlink()
