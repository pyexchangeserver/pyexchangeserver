"""PYEXCHANGE_WEB_* settings and the start-up refusals."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.config import DEFAULT_WEB_WARM_INTERVAL, Config, is_loopback_host

WEB_VARS = (
    "WEB_PORT",
    "WEB_HOST",
    "WEB_ORIGIN",
    "WEB_MAX_BODY",
    "WEB_REQUIRE_TOTP",
    "WEB_MAX_STREAMS",
    "WEB_WARM_INTERVAL",
    "WEB_DEV",
    "HTTP_HOST",
    "TRUSTED_PROXIES",
)


@pytest.fixture(autouse=True)
def clean_web_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in WEB_VARS:
        monkeypatch.delenv(f"PYEXCHANGE_{name}", raising=False)


def env(monkeypatch: pytest.MonkeyPatch, **values: str) -> Config:
    for name, value in values.items():
        monkeypatch.setenv(f"PYEXCHANGE_{name}", value)
    return Config.from_env()


LIVE = {
    "WEB_PORT": "8444",
    "WEB_ORIGIN": "https://webmail.example",
    "TRUSTED_PROXIES": "172.17.0.0/16",
    "HTTP_HOST": "172.17.0.1",
}


def test_the_web_ui_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    config = env(monkeypatch)
    assert config.web_port is None
    assert config.web_startup_errors() == ()
    assert config.web_invalid == ()
    assert config.web_dev is False


def test_the_live_box_settings_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    config = env(monkeypatch, **LIVE, WEB_REQUIRE_TOTP="1")
    assert config.web_port == 8444
    assert config.web_host == ("172.17.0.1",)  # defaults to HTTP_HOST
    assert config.web_origin == "https://webmail.example"
    assert config.web_require_totp is True
    assert config.web_max_streams == 200
    assert config.web_warm_interval == DEFAULT_WEB_WARM_INTERVAL == 60
    assert config.web_max_body_bytes == config.http_max_body_bytes == 64 * 1024 * 1024
    assert config.web_startup_errors() == ()
    assert config.web_invalid == ()


def test_web_host_max_body_streams_and_totp_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    config = env(
        monkeypatch,
        **LIVE,
        WEB_HOST="127.0.0.1, ::1",
        WEB_MAX_BODY="1000",
        WEB_MAX_STREAMS="7",
        WEB_WARM_INTERVAL="0",
        WEB_REQUIRE_TOTP="no",
    )
    assert config.web_host == ("127.0.0.1", "::1")
    assert config.web_max_body_bytes == 1000
    assert config.web_max_streams == 7
    assert config.web_warm_interval == 0  # off
    assert config.web_require_totp is False


def test_the_origin_is_normalised_like_a_browser_serialises_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = env(monkeypatch, **{**LIVE, "WEB_ORIGIN": "HTTPS://WebMail.Example:443/"})
    assert config.web_origin == "https://webmail.example"
    config = env(monkeypatch, **{**LIVE, "WEB_ORIGIN": "https://webmail.example:8445"})
    assert config.web_origin == "https://webmail.example:8445"


def test_refuses_without_an_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    config = env(monkeypatch, **{**LIVE, "WEB_ORIGIN": ""})
    (error,) = config.web_startup_errors()
    assert "PYEXCHANGE_WEB_ORIGIN" in error and "required" in error


@pytest.mark.parametrize(
    "origin",
    ["webmail.example", "ftp://webmail.example", "https://", "https://webmail.example/mail",
     "https://u:p@webmail.example", "https://webmail.example/?a=b", "https://webmail.example:abc"],
)  # fmt: skip
def test_refuses_an_origin_that_is_not_an_origin(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    config = env(monkeypatch, **{**LIVE, "WEB_ORIGIN": origin})
    (error,) = config.web_startup_errors()
    assert "PYEXCHANGE_WEB_ORIGIN" in error


def test_refuses_an_http_origin_unless_dev(monkeypatch: pytest.MonkeyPatch) -> None:
    config = env(monkeypatch, **{**LIVE, "WEB_ORIGIN": "http://webmail.example"})
    (error,) = config.web_startup_errors()
    assert "PYEXCHANGE_WEB_ORIGIN" in error and "https" in error


def test_refuses_without_trusted_proxies_unless_dev(monkeypatch: pytest.MonkeyPatch) -> None:
    live = {k: v for k, v in LIVE.items() if k != "TRUSTED_PROXIES"}
    config = env(monkeypatch, **live)
    (error,) = config.web_startup_errors()
    assert "PYEXCHANGE_TRUSTED_PROXIES" in error


def test_dev_allows_http_loopback_and_no_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    config = env(
        monkeypatch,
        WEB_PORT="18444",
        WEB_HOST="127.0.0.1",
        WEB_ORIGIN="http://127.0.0.1:18444",
        WEB_DEV="1",
    )
    assert config.web_dev is True
    assert config.web_startup_errors() == ()


@pytest.mark.parametrize("host", ["0.0.0.0", "172.17.0.1", "127.0.0.1,10.0.0.5", "example.com"])
def test_dev_is_refused_unless_every_web_host_is_loopback(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    config = env(
        monkeypatch,
        WEB_PORT="18444",
        WEB_HOST=host,
        WEB_ORIGIN="http://127.0.0.1:18444",
        WEB_DEV="1",
    )
    (error,) = config.web_startup_errors()
    assert "PYEXCHANGE_WEB_DEV" in error and "loopback" in error


def test_dev_with_the_default_host_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # WEB_HOST defaults to HTTP_HOST, whose default is 0.0.0.0.
    config = env(monkeypatch, WEB_PORT="18444", WEB_ORIGIN="http://127.0.0.1:18444", WEB_DEV="true")
    assert any("PYEXCHANGE_WEB_DEV" in e for e in config.web_startup_errors())


def test_every_refusal_is_listed_together(monkeypatch: pytest.MonkeyPatch) -> None:
    config = env(monkeypatch, WEB_PORT="8444")
    errors = config.web_startup_errors()
    assert len(errors) == 2
    assert any("PYEXCHANGE_WEB_ORIGIN" in e for e in errors)
    assert any("PYEXCHANGE_TRUSTED_PROXIES" in e for e in errors)


def test_nothing_is_refused_while_the_port_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    config = env(monkeypatch, WEB_DEV="1", WEB_HOST="0.0.0.0", WEB_ORIGIN="nonsense")
    assert config.web_port is None
    assert config.web_startup_errors() == ()


@pytest.mark.parametrize("port", ["abc", "0", "-1", "70000", "80.5"])
def test_an_invalid_port_leaves_the_web_ui_off_and_is_named(
    monkeypatch: pytest.MonkeyPatch, port: str
) -> None:
    config = env(monkeypatch, WEB_PORT=port)
    assert config.web_port is None
    assert config.web_invalid == ("WEB_PORT",)


def test_invalid_values_fall_back_and_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    config = env(
        monkeypatch,
        **LIVE,
        WEB_MAX_BODY="lots",
        WEB_MAX_STREAMS="0",
        WEB_WARM_INTERVAL="-5",
        WEB_REQUIRE_TOTP="maybe",
        WEB_DEV="perhaps",
    )
    assert config.web_invalid == (
        "WEB_MAX_BODY",
        "WEB_MAX_STREAMS",
        "WEB_WARM_INTERVAL",
        "WEB_REQUIRE_TOTP",
        "WEB_DEV",
    )
    assert config.web_warm_interval == DEFAULT_WEB_WARM_INTERVAL
    assert config.web_max_body_bytes == config.http_max_body_bytes
    assert config.web_max_streams == 200
    assert config.web_require_totp is True  # unparseable -> the safe side
    assert config.web_dev is False


@pytest.mark.parametrize(
    ("host", "loopback"),
    [("127.0.0.1", True), ("127.9.9.9", True), ("::1", True), ("[::1]", True), ("localhost", True),
     ("0.0.0.0", False), ("::", False), ("172.17.0.1", False), ("example.com", False)],
)  # fmt: skip
def test_is_loopback_host(host: str, loopback: bool) -> None:
    assert is_loopback_host(host) is loopback


def test_main_refuses_to_start_naming_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    database = tmp_path / "never.db"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{database}")
    monkeypatch.setenv("PYEXCHANGE_WEB_PORT", "8444")
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    monkeypatch.setattr(server_main.web, "run_app", lambda *_a, **_k: pytest.fail("started"))
    caplog.set_level(logging.ERROR, logger="pyexchangeserver")
    with pytest.raises(SystemExit) as raised:
        server_main.main([])
    assert raised.value.code == 2
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "PYEXCHANGE_WEB_ORIGIN" in messages and "PYEXCHANGE_TRUSTED_PROXIES" in messages
    assert not database.exists()  # refused before anything was opened


def test_invalid_web_settings_are_warned_about(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    config = env(monkeypatch, WEB_PORT="nope")
    namespace = logging.getLogger("pyexchangeserver")
    previous = namespace.level  # _configure_logging sets it
    try:
        caplog.set_level(logging.WARNING, logger="pyexchangeserver")
        server_main._configure_logging(config)
        assert any("PYEXCHANGE_WEB_PORT" in r.getMessage() for r in caplog.records)
    finally:
        namespace.setLevel(previous)


def test_a_config_built_in_code_has_the_keep_warm_task_off() -> None:
    # tests (and embedders) build a Config without the environment: no background task unasked
    assert Config().web_warm_interval == 0
