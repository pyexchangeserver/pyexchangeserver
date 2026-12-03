"""The safe restart: restart, wait for the server to answer, revert and
restart again on failure, and an outcome that survives the connection that asked."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

import pyx_admin_helper as helper
from pyexchangeserver.adminops import helperclient as hc

from .admin_helper_env import Box, call, make_box, raw_call, running


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Box]:
    b = make_box(tmp_path, monkeypatch)
    yield b
    b.listener.close()


@pytest.fixture
def sock_path(tmp_path: Path) -> Path:
    return tmp_path / "h.sock"


@pytest.fixture
def served(box: Box, sock_path: Path) -> Iterator[Box]:
    with running(box.cfg, sock_path):
        yield box


def systemctl_calls(box: Box, word: str) -> list[str]:
    return [line for line in box.log if line.startswith(f"systemctl {word}")]


def test_a_healthy_restart_is_ok_and_one_restart_only(served: Box, sock_path: Path) -> None:
    reply = call(sock_path, "restart-server")
    state = reply["data"]["restart"]
    assert reply["ok"] and state["state"] == "ok" and state["reverted"] is False
    assert len(state["attempts"]) == 1 and state["attempts"][0]["answered"] is True
    assert systemctl_calls(served, "restart") == ["systemctl restart pyexchangeserver"]
    assert served.settings()["SMARTHOST"] == "new.example:25"  # nothing reverted


def test_it_waits_for_the_server_to_answer(served: Box, sock_path: Path) -> None:
    served.set("restart_sleep", "0.3")
    state = call(sock_path, "restart-server")["data"]["restart"]
    assert state["state"] == "ok"


def test_a_server_that_comes_up_slowly_is_waited_for(served: Box, sock_path: Path) -> None:
    served.set("active.pyexchangeserver", "activating")
    served.set("restart_mode", "slow")  # an unknown mode leaves the unit as it is: activating
    threading.Timer(
        0.4,
        lambda: (served.shim / "active.pyexchangeserver").write_text("active", encoding="utf-8"),
    ).start()
    state = call(sock_path, "restart-server")["data"]["restart"]
    assert state["state"] == "ok" and state["attempts"][0]["waited_s"] >= 0.3


def test_a_listening_port_is_needed_too(box: Box, sock_path: Path) -> None:
    """is-active alone is not enough: the unit says active but nothing answers on the port."""
    box.listener.close()
    with running(box.cfg, sock_path):
        state = call(sock_path, "restart-server")["data"]["restart"]
    assert state["state"] == "failed" and len(state["attempts"]) == 2
    assert not state["attempts"][0]["answered"]


def test_a_failed_start_reverts_the_settings_and_restarts_again(
    served: Box, sock_path: Path
) -> None:
    served.set("restart_mode", "after-revert")
    reply = call(sock_path, "restart-server")
    state = reply["data"]["restart"]
    assert reply["ok"] and state["state"] == "reverted"
    assert state["reverted"] is True and state["revert_ok"] is True
    assert [a["answered"] for a in state["attempts"]] == [False, True]
    order = [line for line in served.log if " restart " in line]
    assert order == ["systemctl restart pyexchangeserver"] * 2
    # the revert happened between them, inside the helper: the old value is back
    assert served.settings()["SMARTHOST"] == "old.example:25"
    assert "settings_revert" not in served.settings()
    assert "old ones are back" in state["message"]


def test_the_revert_runs_no_command(box: Box, sock_path: Path) -> None:
    """The helper never runs the checkout's pyexchange-admin; it reverts itself."""
    assert not hasattr(helper.Config(), "admin_cli")
    box.set("restart_mode", "after-revert")
    with running(box.cfg, sock_path):
        call(sock_path, "restart-server")
    assert [line.split()[0] for line in box.log] == ["systemctl"] * len(box.log)


def test_a_server_that_never_starts_is_reported_failed(served: Box, sock_path: Path) -> None:
    served.set("restart_mode", "never")
    state = call(sock_path, "restart-server")["data"]["restart"]
    assert state["state"] == "failed" and state["reverted"] is True
    assert len(state["attempts"]) == 2 and "does not answer" in state["message"]
    assert len(systemctl_calls(served, "restart")) == 2  # never a loop


def test_a_failing_revert_command_is_reported_and_the_restart_still_happens(
    served: Box, sock_path: Path
) -> None:
    served.set("restart_mode", "after-revert")
    served.break_database()
    state = call(sock_path, "restart-server")["data"]["restart"]
    assert state["reverted"] is True and state["revert_ok"] is False
    assert state["state"] == "failed"  # the unit stays down: nothing was reverted
    assert "not there" in state["revert_detail"]


def test_a_missing_database_does_not_crash_the_helper(box: Box, sock_path: Path) -> None:
    box.break_database()
    box.set("restart_mode", "never")
    with running(box.cfg, sock_path):
        state = call(sock_path, "restart-server")["data"]["restart"]
        assert state["revert_ok"] is False and state["state"] == "failed"
        assert call(sock_path, "status")["ok"]


def test_systemctl_restart_failing_counts_as_no_answer(served: Box, sock_path: Path) -> None:
    served.set("restart_mode", "rc1")
    state = call(sock_path, "restart-server")["data"]["restart"]
    assert state["attempts"][0]["restart_rc"] == 1 and state["state"] == "failed"
    assert state["attempts"][0]["answered"] is False


def test_only_one_restart_at_a_time(served: Box, sock_path: Path) -> None:
    served.set("restart_sleep", "0.8")
    first: dict = {}
    t = threading.Thread(target=lambda: first.update(call(sock_path, "restart-server")))
    t.start()
    for _ in range(100):
        if (served.cfg.restart_state).exists():
            break
        time.sleep(0.02)
    second = call(sock_path, "restart-server")
    assert second["ok"] is False and second["error"] == "busy"
    during = call(sock_path, "status")["data"]["restart"]
    assert during["state"] == "running"
    t.join(10)
    assert first["data"]["restart"]["state"] == "ok"
    assert len(systemctl_calls(served, "restart")) == 1
    # and a new one is accepted once the first is over
    served.shim.joinpath("restart_sleep").unlink()
    assert call(sock_path, "restart-server")["ok"] is True


def test_the_outcome_is_persisted_and_fetched_by_a_later_status(
    served: Box, sock_path: Path
) -> None:
    """The server that asked for the restart is the one being restarted: its connection dies.
    The outcome must still be readable afterwards."""
    served.set("restart_mode", "after-revert")
    served.set("restart_sleep", "0.3")
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(str(sock_path))
        s.sendall(b'{"verb":"restart-server"}\n')
    # the caller is gone before the answer; the helper carries on and survives the failed send
    for _ in range(200):
        state = (call(sock_path, "status")["data"]["restart"]) or {}
        if state.get("state") in ("ok", "reverted", "failed"):
            break
        time.sleep(0.05)
    assert state["state"] == "reverted" and state["finished_at"]
    on_disk = json.loads(served.cfg.restart_state.read_text(encoding="utf-8"))
    assert on_disk["state"] == "reverted"


def test_the_state_file_is_private_and_has_no_temp_leftovers(served: Box, sock_path: Path) -> None:
    call(sock_path, "restart-server")
    path = served.cfg.restart_state
    assert path.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["restart.json"]


def test_a_stale_running_record_reads_as_interrupted(served: Box, sock_path: Path) -> None:
    served.cfg.state_dir.mkdir(parents=True)
    served.cfg.restart_state.write_text(
        json.dumps({"state": "running", "started_at": "2026-11-06T10:00:00Z", "attempts": []}),
        encoding="utf-8",
    )
    state = call(sock_path, "status")["data"]["restart"]
    assert state["state"] == "interrupted"


def test_garbage_in_the_state_file_is_ignored(served: Box, sock_path: Path) -> None:
    served.cfg.state_dir.mkdir(parents=True)
    served.cfg.restart_state.write_text("{not json", encoding="utf-8")
    assert call(sock_path, "status")["data"]["restart"] is None
    assert call(sock_path, "restart-server")["data"]["restart"]["state"] == "ok"


def test_restart_takes_no_arguments(served: Box, sock_path: Path) -> None:
    for args in ({"unit": "sshd"}, {"port": 22}, {"cmd": "id; reboot"}):
        assert call(sock_path, "restart-server", args)["error"] == "bad_request"
    assert systemctl_calls(served, "restart") == []


def test_only_the_configured_unit_is_ever_restarted(served: Box, sock_path: Path) -> None:
    call(sock_path, "restart-server")
    assert set(systemctl_calls(served, "restart")) == {"systemctl restart pyexchangeserver"}


def test_a_peer_that_is_not_allowed_cannot_restart(box: Box, sock_path: Path) -> None:
    import dataclasses

    cfg = dataclasses.replace(box.cfg, allowed_uids=(os.getuid() + 1,))
    with running(cfg, sock_path):
        assert raw_call(sock_path, b'{"verb":"restart-server"}\n')["error"] == "forbidden"
    assert systemctl_calls(box, "restart") == []


# the client ------------------------------------------------------------------------------------


async def test_client_restart_server_returns_the_typed_outcome(
    served: Box, sock_path: Path
) -> None:
    served.set("restart_mode", "after-revert")
    state = await hc.HelperClient(str(sock_path)).restart_server()
    assert isinstance(state, hc.RestartState)
    assert state.state == "reverted" and state.reverted and state.revert_ok and state.finished


async def test_client_reads_the_outcome_from_status_after_a_lost_answer(
    served: Box, sock_path: Path
) -> None:
    served.set("restart_sleep", "0.5")
    client = hc.HelperClient(str(sock_path), timeouts={"restart-server": 0.1})
    with pytest.raises(hc.HelperTimeout):
        await client.restart_server()  # the answer did not come in time...
    for _ in range(100):
        status = await client.status()
        if status.restart and status.restart.finished:
            break
        time.sleep(0.05)
    assert status.restart is not None and status.restart.state == "ok"  # ...but the outcome is here
