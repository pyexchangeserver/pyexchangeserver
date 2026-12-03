"""P-2: the root config backup checked that a file was regular and read it later. The server can
write ``/etc/pyexchangeserver/dkim``, so it could swap a selected file for a symlink in that gap and
have root read any file into the bundle. Files are now opened with ``O_NOFOLLOW`` and the
descriptor itself is checked (and read, and stat-ed)."""

from __future__ import annotations

import os
import tarfile
from pathlib import Path

import pytest

from pyxops import bundle
from pyxops.common import Settings


def swap_after_selection(monkeypatch: pytest.MonkeyPatch, victim: Path, target: Path) -> None:
    real = bundle.select_files

    def select_then_swap(settings: Settings) -> list[bundle.Member]:
        members = real(settings)
        assert any(m.path == victim for m in members)
        victim.unlink()
        victim.symlink_to(target)  # the race, won
        return members

    monkeypatch.setattr(bundle, "select_files", select_then_swap)


def test_a_file_swapped_for_a_symlink_after_selection_is_not_read(
    box: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = tmp_path / "root-only-secret"
    secret.write_text("TOP-SECRET-OF-ROOT", encoding="utf-8")
    victim = box.etc_dir / "dkim" / "default.private"
    swap_after_selection(monkeypatch, victim, secret)
    out = tmp_path / "b.tar.gz"
    with pytest.raises(bundle.BundleError, match="not a regular file"):
        bundle.build_bundle(box, out)
    assert not out.exists()


def test_a_directory_swapped_in_after_selection_is_refused(
    box: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    victim = box.etc_dir / "dkim" / "default.private"
    real = bundle.select_files

    def select_then_swap(settings: Settings) -> list[bundle.Member]:
        members = real(settings)
        victim.unlink()
        victim.mkdir()
        return members

    monkeypatch.setattr(bundle, "select_files", select_then_swap)
    with pytest.raises(bundle.BundleError, match="not a regular file"):
        bundle.build_bundle(box, tmp_path / "b.tar.gz")


def test_the_file_is_opened_with_o_nofollow(box: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    flags: list[int] = []
    real_open = os.open

    def spy(path: Path, flag: int, mode: int = 0o777) -> int:
        if Path(path).is_relative_to(box.etc_dir):
            flags.append(flag)
        return real_open(path, flag, mode)

    monkeypatch.setattr(bundle.os, "open", spy)
    bundle.build_bundle(box, box.etc_dir.parent / "out.tar.gz")
    assert flags and all(f & os.O_NOFOLLOW for f in flags)


def test_the_bundle_of_ordinary_files_is_unchanged(box: Settings, tmp_path: Path) -> None:
    out = tmp_path / "b.tar.gz"
    res = bundle.build_bundle(box, out)
    assert res.files > 0
    with tarfile.open(out) as tf:
        env = tf.extractfile("etc/pyexchangeserver/pyexchange.env")
        assert env is not None
        assert env.read() == (box.etc_dir / "pyexchange.env").read_bytes()
        member = tf.getmember("etc/pyexchangeserver/pyexchange.env")
        assert member.mode == (box.etc_dir / "pyexchange.env").stat().st_mode & 0o777


def test_a_file_over_the_limit_is_still_refused(box: Settings, tmp_path: Path) -> None:
    (box.etc_dir / "big.bin").write_bytes(b"x" * (bundle.MAX_FILE_BYTES + 1))
    with pytest.raises(bundle.BundleError, match="limit"):
        bundle.build_bundle(box, tmp_path / "b.tar.gz")
