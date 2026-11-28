"""``Store``: one value for each key, versions for the whole store, and limits."""

from __future__ import annotations

import pytest

from rulfo import Store, Value


def test_a_new_store_has_no_value_and_version_0() -> None:
    store = Store()
    assert store.version == 0
    assert len(store) == 0
    assert store.get("a") == Value("a", None, 0)


def test_versions_go_up_over_all_keys() -> None:
    store = Store()
    assert store.put("a", b"1") == 1
    assert store.put("b", b"2") == 2
    assert store.put("a", b"3") == 3
    assert store.get("a") == Value("a", b"3", 3)
    assert store.get("b") == Value("b", b"2", 2)
    assert store.version == 3


def test_a_key_without_a_value_has_the_highest_version_of_the_store() -> None:
    store = Store()
    store.put("a", b"1")
    store.put("a", b"2")
    assert store.get("never") == Value("never", None, 2)


def test_remove_takes_a_new_version_and_keeps_nothing() -> None:
    store = Store()
    store.put("a", b"1")
    assert store.remove("a") == 2
    assert store.get("a") == Value("a", None, 2)
    assert len(store) == 0
    assert store.stored_bytes == 0
    store.put("b", b"x")
    assert store.get("a") == Value("a", None, 3)  # no tombstone: the version of the store


def test_remove_of_a_key_with_no_value_changes_nothing() -> None:
    store = Store()
    store.put("a", b"1")
    told: list[str] = []
    store.subscribe("b", told.append)
    assert store.remove("b") == 1
    assert store.remove("b", version=9) == 1
    assert store.version == 1
    assert told == []


def test_a_program_can_pass_a_higher_version() -> None:
    store = Store()
    assert store.put("a", b"1", version=10) == 10
    assert store.put("b", b"2") == 11
    assert store.remove("b", version=20) == 20
    assert store.version == 20


@pytest.mark.parametrize("version", [0, 5, 2**64, -1])
def test_a_version_that_is_not_higher_is_refused_for_any_key(version: int) -> None:
    store = Store()
    store.put("a", b"1", version=5)
    with pytest.raises(ValueError, match="version"):
        store.put("b", b"2", version=version)
    with pytest.raises(ValueError, match="version"):
        store.remove("a", version=version)
    assert store.get("a") == Value("a", b"1", 5)
    assert store.get("b") == Value("b", None, 5)


def test_the_highest_version_of_the_wire_is_the_last_one() -> None:
    store = Store()
    assert store.put("a", b"1", version=2**64 - 1) == 2**64 - 1
    with pytest.raises(ValueError, match="version"):
        store.put("a", b"2")


@pytest.mark.parametrize("key", ["", "k" * 65536, "\ud800"])
def test_a_bad_key_is_refused(key: str) -> None:
    store = Store()
    with pytest.raises(ValueError):  # noqa: PT011 -- a UnicodeEncodeError is one too
        store.put(key, b"x")
    with pytest.raises(ValueError):  # noqa: PT011
        store.remove(key)
    assert store.version == 0


def test_the_longest_key_is_accepted() -> None:
    store = Store()
    assert store.put("k" * 65535, b"") == 1


def test_a_value_above_max_value_is_refused() -> None:
    store = Store(max_value=4)
    store.put("a", b"1234")
    with pytest.raises(ValueError, match="max_value"):
        store.put("a", b"12345")
    assert store.get("a") == Value("a", b"1234", 1)


def test_a_new_key_above_max_keys_is_refused_and_a_known_key_is_not() -> None:
    store = Store(max_keys=2)
    store.put("a", b"1")
    store.put("b", b"1")
    with pytest.raises(ValueError, match="max_keys"):
        store.put("c", b"1")
    assert store.put("a", b"2") == 3
    store.remove("b")
    assert store.put("c", b"1") == 5


def test_max_bytes_counts_keys_and_values_and_a_replaced_value_once() -> None:
    store = Store(max_bytes=10)
    store.put("ab", b"123")  # 5
    store.put("cd", b"123")  # 10
    assert store.stored_bytes == 10
    with pytest.raises(ValueError, match="max_bytes"):
        store.put("ab", b"1234")
    assert store.put("ab", b"12") == 3
    assert store.stored_bytes == 9
    assert store.put("ab", b"123") == 4
    store.remove("cd")
    assert store.stored_bytes == 5


def test_a_call_that_fails_tells_no_listener_and_takes_no_version() -> None:
    store = Store(max_value=1)
    told: list[str] = []
    store.subscribe("a", told.append)
    with pytest.raises(ValueError, match="max_value"):
        store.put("a", b"12")
    with pytest.raises(TypeError):
        store.put("a", "text")  # pyright: ignore[reportArgumentType]
    assert told == []
    assert store.version == 0


def test_the_value_is_copied() -> None:
    store = Store()
    body = bytearray(b"abc")
    store.put("a", body)  # pyright: ignore[reportArgumentType]
    body[0] = 0
    assert store.get("a").body == b"abc"


def test_a_listener_is_told_of_its_key_only_and_after_the_change() -> None:
    store = Store()
    seen: list[Value] = []
    store.subscribe("a", lambda key: seen.append(store.get(key)))
    store.put("b", b"x")
    store.put("a", b"1")
    store.remove("a")
    assert seen == [Value("a", b"1", 2), Value("a", None, 3)]


def test_unsubscribe_stops_the_calls_and_keeps_nothing() -> None:
    store = Store()
    told: list[str] = []
    store.subscribe("a", told.append)
    store.subscribe("a", told.append)  # the same listener twice is kept once
    store.put("a", b"1")
    assert told == ["a"]
    store.unsubscribe("a", told.append)
    store.unsubscribe("a", told.append)
    store.unsubscribe("never", told.append)
    store.put("a", b"2")
    assert told == ["a"]
    assert not store._listeners  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


def test_a_listener_that_leaves_while_the_others_are_told() -> None:
    store = Store()
    told: list[str] = []

    def first(key: str) -> None:
        told.append("first")
        store.unsubscribe(key, first)

    def second(_: str) -> None:
        told.append("second")

    store.subscribe("a", first)
    store.subscribe("a", second)
    store.put("a", b"1")
    store.put("a", b"2")
    assert told == ["first", "second", "second"]


def test_a_negative_limit_is_refused() -> None:
    with pytest.raises(ValueError, match="negative"):
        Store(max_keys=-1)
