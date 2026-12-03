"""The config bundle: what goes in (never ssec.key), that it verifies and untars, that tampering and
omissions are caught."""

from __future__ import annotations

import dataclasses
import io
import json
import tarfile
from pathlib import Path

import pytest

from pyxops import bundle
from pyxops.common import Settings

SSEC_TEXT = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU="


def member_bytes(tf: tarfile.TarFile, name: str) -> bytes:
    fh = tf.extractfile(name)
    assert fh is not None
    return fh.read()


def names(tar_path: Path) -> list[str]:
    with tarfile.open(tar_path) as tf:
        return tf.getnames()


def test_selection_covers_env_dkim_units_and_extra_files(box: Settings) -> None:
    arcs = {m.arcname for m in bundle.select_files(box)}
    assert "etc/pyexchangeserver/pyexchange.env" in arcs
    assert "etc/pyexchangeserver/dkim/default.private" in arcs
    assert "etc/pyexchangeserver/backup/s3.env" in arcs
    assert "etc/pyexchangeserver/backup/ntfy.env" in arcs
    assert "etc/pyexchangeserver/rspamd-controller.password" in arcs
    assert "etc/systemd/system/pyexchangeserver.service" in arcs
    assert "etc/systemd/system/litestream.service" in arcs
    assert "etc/systemd/system/pyx-monitor.timer" in arcs
    extra = box.extra_files[0]
    assert f"extra/files/{extra.as_posix().lstrip('/')}" in arcs
    # none given (the default): nothing extra, and no name of any front door anywhere
    bare = dataclasses.replace(box, bundle_extra_files="")
    assert not any(
        a.startswith("extra/files/") for a in (m.arcname for m in bundle.select_files(bare))
    )


def test_selection_never_includes_the_sse_c_key(box: Settings) -> None:
    arcs = {m.arcname for m in bundle.select_files(box)}
    assert not any(a.endswith("ssec.key") for a in arcs)
    # ... wherever a copy of it is found, whatever it sits next to
    (box.etc_dir / "dkim" / "ssec.key").write_text(SSEC_TEXT, encoding="utf-8")
    (box.etc_dir / "nested" / "deeper").mkdir(parents=True)
    (box.etc_dir / "nested" / "deeper" / "ssec.key").write_text(SSEC_TEXT, encoding="utf-8")
    (box.etc_dir / "nested" / "deeper" / "ok.txt").write_text("fine", encoding="utf-8")
    arcs = {m.arcname for m in bundle.select_files(box)}
    assert not any(a.endswith("ssec.key") for a in arcs)
    assert "etc/pyexchangeserver/nested/deeper/ok.txt" in arcs


def test_selection_also_skips_anything_that_looks_like_a_copy_of_the_key(box: Settings) -> None:
    for name in ("ssec.key.old", "ssec.key~", "SSEC.KEY", "ssec.bak", "ssec-new.key"):
        (box.etc_dir / "backup" / name).write_text(SSEC_TEXT, encoding="utf-8")
    arcs = {m.arcname for m in bundle.select_files(box)}
    assert not any("ssec" in a.lower() for a in arcs)


def test_a_stray_copy_of_the_key_inside_another_file_fails_the_build(
    box: Settings, tmp_path: Path
) -> None:
    (box.etc_dir / "notes.txt").write_text(f"remember: {SSEC_TEXT}\n", encoding="utf-8")
    out = tmp_path / "b.tar.gz"
    with pytest.raises(bundle.BundleError, match="contains the backup encryption key"):
        bundle.build_bundle(box, out, forbidden=(SSEC_TEXT,))
    assert not out.exists()
    # without the guard (no key known) the same tree builds, which is why config_backup passes it
    assert bundle.build_bundle(box, out).files > 0


def test_selection_skips_symlinks_and_directories(box: Settings, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("not part of the box", encoding="utf-8")
    (box.etc_dir / "link").symlink_to(outside)
    arcs = {m.arcname for m in bundle.select_files(box)}
    assert "etc/pyexchangeserver/link" not in arcs
    assert "etc/pyexchangeserver/dkim" not in arcs  # a directory itself is not a member


def test_build_and_verify_roundtrip(box: Settings, tmp_path: Path) -> None:
    out = tmp_path / "2026-10-16.tar.gz"
    built = bundle.build_bundle(box, out, lambda: (b"RDBDATA", "included"))
    assert built.path == out and out.stat().st_mode & 0o777 == 0o600
    assert bundle.verify_bundle(out) == []
    got = names(out)
    assert got[0] == "MANIFEST.json"
    assert "extra/rspamd-redis-dump.rdb" in got
    assert not any(n.endswith("ssec.key") for n in got)
    with tarfile.open(out) as tf:
        manifest = json.loads(member_bytes(tf, "MANIFEST.json"))
        everything = b"".join(member_bytes(tf, n) for n in got)
    assert manifest["redis"] == "included"
    assert {f["path"] for f in manifest["files"]} == set(got) - {"MANIFEST.json"}
    # the secret VALUES of the key file are nowhere in the archive either
    assert SSEC_TEXT.encode() not in everything


def test_redis_is_optional(box: Settings, tmp_path: Path) -> None:
    out = tmp_path / "b.tar.gz"
    built = bundle.build_bundle(box, out, lambda: (None, "not included: no container"))
    assert built.redis.startswith("not included")
    assert "extra/rspamd-redis-dump.rdb" not in names(out)
    assert bundle.verify_bundle(out) == []


def test_extract_restores_the_files_with_their_content(box: Settings, tmp_path: Path) -> None:
    out = tmp_path / "b.tar.gz"
    bundle.build_bundle(box, out)
    dest = tmp_path / "restore"
    dest.mkdir()
    files = bundle.extract_bundle(out, dest)
    assert "etc/pyexchangeserver/pyexchange.env" in files
    assert (dest / "etc/pyexchangeserver/pyexchange.env").read_text(encoding="utf-8") == (
        box.etc_dir / "pyexchange.env"
    ).read_text(encoding="utf-8")
    assert (dest / "etc/pyexchangeserver/dkim/default.private").exists()


def _rewrite(src: Path, dst: Path, edit) -> None:  # noqa: ANN001
    members: dict[str, bytes] = {}
    with tarfile.open(src) as tf:
        for m in tf:
            f = tf.extractfile(m)
            members[m.name] = f.read() if f else b""
    edit(members)
    with tarfile.open(dst, "w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


def test_verify_catches_an_ssec_key_smuggled_in(box: Settings, tmp_path: Path) -> None:
    good = tmp_path / "good.tar.gz"
    bundle.build_bundle(box, good)
    bad = tmp_path / "bad.tar.gz"
    _rewrite(good, bad, lambda m: m.update({"etc/pyexchangeserver/backup/ssec.key": b"k"}))
    problems = bundle.verify_bundle(bad)
    assert any("ssec.key" in p and "must never" in p for p in problems)


def test_verify_catches_tampering_missing_members_and_garbage(
    box: Settings, tmp_path: Path
) -> None:
    good = tmp_path / "good.tar.gz"
    bundle.build_bundle(box, good)

    tampered = tmp_path / "tampered.tar.gz"
    _rewrite(
        good, tampered, lambda m: m.update({"etc/pyexchangeserver/pyexchange.env": b"changed"})
    )
    assert any("checksum" in p for p in bundle.verify_bundle(tampered))

    no_env = tmp_path / "noenv.tar.gz"

    def drop(m: dict[str, bytes]) -> None:
        del m["etc/pyexchangeserver/pyexchange.env"]
        manifest = json.loads(m["MANIFEST.json"])
        manifest["files"] = [
            f for f in manifest["files"] if not f["path"].endswith("pyexchange.env")
        ]
        m["MANIFEST.json"] = json.dumps(manifest).encode()

    _rewrite(good, no_env, drop)
    assert any(
        "required member missing" in p and "pyexchange.env" in p
        for p in bundle.verify_bundle(no_env)
    )

    no_manifest = tmp_path / "nomanifest.tar.gz"
    _rewrite(good, no_manifest, lambda m: m.pop("MANIFEST.json"))
    assert bundle.verify_bundle(no_manifest) == ["MANIFEST.json is missing"]

    junk = tmp_path / "junk.tar.gz"
    junk.write_bytes(b"this is not a tarball")
    assert bundle.verify_bundle(junk)[0].startswith("cannot read the archive")


def test_verify_requires_a_dkim_key(box: Settings, tmp_path: Path) -> None:
    (box.etc_dir / "dkim" / "default.private").unlink()
    out = tmp_path / "b.tar.gz"
    with pytest.raises(bundle.BundleError, match="dkim"):
        bundle.build_bundle(box, out)
    assert not out.exists()  # a bundle that fails verification is never left behind


def test_unsafe_member_names_are_rejected(box: Settings, tmp_path: Path) -> None:
    good = tmp_path / "good.tar.gz"
    bundle.build_bundle(box, good)
    bad = tmp_path / "evil.tar.gz"
    _rewrite(good, bad, lambda m: m.update({"../../etc/passwd": b"x"}))
    assert any("unsafe member name" in p for p in bundle.verify_bundle(bad))


def test_oversized_file_fails_the_build(
    box: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bundle, "MAX_FILE_BYTES", 10)
    with pytest.raises(bundle.BundleError, match="limit"):
        bundle.build_bundle(box, tmp_path / "b.tar.gz")


def test_selection_picks_up_pyx_socket_units(box: Settings) -> None:
    (box.systemd_dir / "pyx-admin-helper.socket").write_text(
        "[Socket]\nListenStream=/run/x\n", encoding="utf-8"
    )
    (box.systemd_dir / "other.socket").write_text("[Socket]\n", encoding="utf-8")
    arcs = {m.arcname for m in bundle.select_files(box)}
    assert "etc/systemd/system/pyx-admin-helper.socket" in arcs
    assert "etc/systemd/system/other.socket" not in arcs


def test_a_member_keeps_the_owner_of_its_file(box: Settings, tmp_path: Path) -> None:
    """GNU tar run as root on a restore keeps the archived owner: the DKIM keys and the env file
    must not all come back root:root (the server's account could not read them)."""
    import os
    import pwd

    if os.geteuid() != 0:
        pytest.skip("needs root to give a file another owner")
    nobody = pwd.getpwnam("nobody")
    key = box.etc_dir / "dkim" / "default.private"
    os.chown(key, nobody.pw_uid, nobody.pw_gid)
    out = tmp_path / "bundle.tar.gz"
    bundle.build_bundle(box, out)
    with tarfile.open(out) as tf:
        owned = tf.getmember("etc/pyexchangeserver/dkim/default.private")
        plain = tf.getmember("etc/pyexchangeserver/pyexchange.env")
    assert (owned.uid, owned.uname) == (nobody.pw_uid, "nobody")
    assert plain.uid == os.stat(box.etc_dir / "pyexchange.env").st_uid
