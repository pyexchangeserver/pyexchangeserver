"""Audit A3: :class:`~pyexchangeserver.web.core.turns.Turns`, one at a time per key."""

from __future__ import annotations

import asyncio

import pytest

from pyexchangeserver.web.core.turns import QueueFullError, Turns


async def _run(turns: Turns, key: str | None, log: list[str], name: str, hold: float = 0.0) -> None:
    async with turns.turn(key):
        log.append(f"{name}:in")
        await asyncio.sleep(hold)
        log.append(f"{name}:out")


async def test_one_key_runs_one_at_a_time_in_arrival_order() -> None:
    turns = Turns()
    log: list[str] = []
    await asyncio.gather(*(_run(turns, "a", log, str(i), 0.01) for i in range(4)))
    assert log == [f"{i}:{edge}" for i in range(4) for edge in ("in", "out")]


async def test_different_keys_and_no_key_run_together() -> None:
    turns = Turns()
    log: list[str] = []
    await asyncio.gather(
        _run(turns, "a", log, "a", 0.02),
        _run(turns, "b", log, "b", 0.02),
        _run(turns, None, log, "n", 0.02),
    )
    assert sorted(log[:3]) == ["a:in", "b:in", "n:in"]


async def test_a_full_queue_refuses_at_once_for_the_key_and_for_the_total() -> None:
    turns = Turns(per_key=2, total=3)
    release = asyncio.Event()

    async def hold(key: str) -> None:
        async with turns.turn(key):
            await release.wait()

    first = [asyncio.create_task(hold("a")) for _ in range(2)]
    await asyncio.sleep(0)
    with pytest.raises(QueueFullError):
        async with turns.turn("a"):  # a third for key a: over the per-key bound
            raise AssertionError("must not run")
    other = asyncio.create_task(hold("b"))
    await asyncio.sleep(0)
    assert turns.in_use == 3
    for key in ("c", None, "b"):  # the total is reached: nobody else gets in
        with pytest.raises(QueueFullError):
            async with turns.turn(key):
                raise AssertionError("must not run")
    release.set()
    await asyncio.gather(*first, other)
    assert turns.in_use == 0
    async with turns.turn("a"):  # and the room is back
        pass


async def test_a_refused_request_leaves_no_trace_and_state_is_forgotten() -> None:
    turns = Turns(per_key=1, total=10)
    async with turns.turn("a"):
        with pytest.raises(QueueFullError):
            async with turns.turn("a"):
                pass
        assert turns.in_use == 1
    assert turns.in_use == 0
    assert not turns._locks and not turns._held  # noqa: SLF001


async def test_an_exception_or_a_cancel_in_the_body_frees_the_turn() -> None:
    turns = Turns(per_key=3, total=10)
    with pytest.raises(ValueError):
        async with turns.turn("a"):
            raise ValueError
    gate = asyncio.Event()

    async def waiter() -> None:
        async with turns.turn("a"):
            await gate.wait()

    running = asyncio.create_task(waiter())
    queued = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    queued.cancel()  # a waiter that goes away gives its place up
    with pytest.raises(asyncio.CancelledError):
        await queued
    gate.set()
    await running
    assert turns.in_use == 0 and not turns._held  # noqa: SLF001
