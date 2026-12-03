"""The IMAP server is removed (owner decision, 2026-10-18), not merely switched off.

The owner's clients use EAS (iPhone) and EWS (Mac); nothing used IMAP, and its listeners on 993 and
1143 were open to the internet and probed. These tests pin that it stays gone: no package, no
settings, no listener at startup, and no line for it in the startup log. Ports 587/465 (MSA) stay.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import logging
from pathlib import Path

import pytest
from aiohttp import web

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.config import Config


def test_the_imap_package_is_gone() -> None:
    assert importlib.util.find_spec("pyexchangeserver.imap") is None
    assert importlib.util.find_spec("pyexchangeserver.store.imap") is None


def test_config_has_no_imap_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # An old env file that still sets them is ignored, never an error.
    monkeypatch.setenv("PYEXCHANGE_IMAP_HOST", "0.0.0.0,::")
    monkeypatch.setenv("PYEXCHANGE_IMAP_PORT", "1143")
    monkeypatch.setenv("PYEXCHANGE_IMAPS_PORT", "993")
    config = Config.from_env()
    assert not [f.name for f in dataclasses.fields(config) if "imap" in f.name.lower()]


def test_startup_names_no_imap_listener_and_keeps_msa(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{tmp_path / 'm.db'}")
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    with caplog.at_level(logging.INFO, logger="pyexchangeserver"):
        assert server_main.main([]) == 0
    (line,) = [r.getMessage() for r in caplog.records if "pyexchangeserver: EAS" in r.getMessage()]
    assert "IMAP" not in line and "SMTP :" in line
    assert not hasattr(server_main, "_bind_imaps")
    assert not hasattr(server_main, "ImapServer")
    assert len(captured) == 1
