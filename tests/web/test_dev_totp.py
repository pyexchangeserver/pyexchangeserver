"""``scripts/web_dev_totp.py`` (two-step on the throwaway instance) and ``--require-totp``."""

from __future__ import annotations

import importlib.util
import shutil
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import select

from pyexchangeserver.store import (
    WebTotp,
    create_db_engine,
    create_session_factory,
    init_schema,
    session_scope,
)
from pyexchangeserver.web.core import totp

from .harness import PASSWORD, add_user
from .test_dev_instance import dev

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "web_dev_totp.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("web_dev_totp", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["web_dev_totp"] = module
    spec.loader.exec_module(module)
    return module


tool = _load()


def _instance(directory: Path) -> None:
    dev.prepare_directory(directory)
    engine = create_db_engine(f"sqlite+pysqlite:///{directory / 'web-dev.db'}")
    init_schema(engine)
    add_user(create_session_factory(engine), "alice@example.invalid", password=PASSWORD)
    engine.dispose()


def test_enable_then_code_prints_codes_the_server_accepts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    directory = Path(tempfile.gettempdir()) / f"web-dev-totp-test-{time.monotonic_ns()}"
    try:
        _instance(directory)
        assert tool.main(["enable", "alice@example.invalid", "--dir", str(directory)]) == 0
        out = capsys.readouterr().out
        assert "secret:" in out and out.count("-") >= 30  # ten recovery codes of four groups
        assert tool.main(["enable", "alice@example.invalid", "--dir", str(directory)]) == 1
        capsys.readouterr()
        assert tool.main(["code", "alice@example.invalid", "--dir", str(directory)]) == 0
        printed = capsys.readouterr().out.strip()
        assert len(printed) == 6 and printed.isdigit()
        engine = create_db_engine(f"sqlite+pysqlite:///{directory / 'web-dev.db'}")
        with session_scope(create_session_factory(engine)) as session:
            row = session.scalar(select(WebTotp))
            assert row is not None
            assert totp.match_step(row.secret, printed, datetime.now(UTC)) is not None
        engine.dispose()
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def test_the_tool_refuses_a_directory_that_is_not_a_dev_instance(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="not a web dev instance"):
        tool.main(["code", "alice@example.invalid", "--dir", str(tmp_path)])
    outside = Path(tempfile.gettempdir()) / f"web-dev-totp-test-{time.monotonic_ns()}"
    outside.mkdir()
    try:
        with pytest.raises(SystemExit, match="not a web dev instance"):
            tool.main(["code", "alice@example.invalid", "--dir", str(outside)])
    finally:
        outside.rmdir()


def test_require_totp_flag_sets_the_setting_in_the_clean_environment() -> None:
    assert "PYEXCHANGE_WEB_REQUIRE_TOTP" not in dev.build_environment(dev.Settings())
    on = dev.build_environment(dev.Settings(require_totp=True))
    assert on["PYEXCHANGE_WEB_REQUIRE_TOTP"] == "1"
    assert dev.refusals(on) == []
    assert dev.parse_args(["--require-totp"]).require_totp is True
    assert dev.parse_args([]).require_totp is False
