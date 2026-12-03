"""The rehearsal's seams are off by default and refused outside development."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.setup import runner, testhooks

from .harness import make_config


def test_no_variable_no_hooks(tmp_path: Path, factory: sessionmaker[Session]) -> None:
    assert testhooks.load(make_config(tmp_path, factory)) is None


def test_the_variable_without_web_dev_is_refused(
    tmp_path: Path, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "hooks.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv(testhooks.ENV, str(path))
    with pytest.raises(testhooks.HooksRefusedError):
        testhooks.load(make_config(tmp_path, factory))
    # and setup mode itself will not start, rather than run with a fake DNS
    assert runner.run_setup(make_config(tmp_path, factory), factory) == 2


async def test_the_table_resolver_answers_from_the_file(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    path.write_text(json.dumps({"dns": {"a.example.test|A": ["192.0.2.1"]}}), encoding="utf-8")
    resolver = testhooks.TableResolver(path)
    found = await resolver.query("9.9.9.9", "A.Example.test.", "A", recursion=True)
    assert found.status == "ok" and found.values == ("192.0.2.1",)
    assert (await resolver.query("9.9.9.9", "b.example.test", "A", recursion=True)).status == (
        "nodata"
    )


def test_the_hooks_are_refused_on_a_public_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "hooks.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv(testhooks.ENV, str(path))
    public = Config(web_dev=True, http_host=("0.0.0.0",), setup_port=8445)  # noqa: S104
    with pytest.raises(testhooks.HooksRefusedError):
        testhooks.load(public)
    local = Config(web_dev=True, http_host=("127.0.0.1",), web_host=("127.0.0.1",))
    assert testhooks.load(local) is not None
