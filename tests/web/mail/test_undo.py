"""``undo.UndoStore``: what a message action moved, kept for its Undo."""

from __future__ import annotations

from pyexchangeserver.web.apps.mail.undo import UndoStore


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_an_undo_is_found_by_its_id_for_its_own_session_only() -> None:
    store = UndoStore()
    undo_id = store.put("alice", [(5, 1), (6, 1)])
    assert undo_id and len(undo_id) < 32
    assert store.get("alice", undo_id) == ((5, 1), (6, 1))
    assert store.get("mallory", undo_id) is None
    assert store.get("alice", "guess") is None
    store.discard("alice", undo_id)
    assert store.get("alice", undo_id) is None


def test_nothing_moved_gives_no_id_and_ids_do_not_repeat() -> None:
    store = UndoStore()
    assert store.put("alice", []) == ""
    assert len({store.put("alice", [(n, 1)]) for n in range(50)}) == 50


def test_an_undo_expires() -> None:
    clock = Clock()
    store = UndoStore(ttl=60, clock=clock)
    undo_id = store.put("alice", [(5, 1)])
    clock.now += 59
    assert store.get("alice", undo_id) is not None
    clock.now += 2
    assert store.get("alice", undo_id) is None


def test_the_store_is_bounded_per_session_and_in_all() -> None:
    store = UndoStore(per_session=3, total=5)
    ids = [store.put("alice", [(n, 1)]) for n in range(6)]
    assert [store.get("alice", i) is not None for i in ids] == [False] * 3 + [True] * 3
    others = [store.put(f"user{n}", [(n, 1)]) for n in range(4)]
    assert sum(1 for i in ids[3:] if store.get("alice", i)) + 4 <= 5 + 1
    assert store.get("user3", others[3]) is not None, "the newest is kept when the store is full"
    assert len(store._entries) <= 5  # noqa: SLF001
