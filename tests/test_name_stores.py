"""``Server(name_stores=...)``: a value for one name, which no other name can read (rule 15)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from rulfo import Config, NameStores, Peer, Server, Store, Watch
from test_peer_asyncio import run, until
from test_server import kept, network

A_SECRET = b"secret of a"
B_SECRET = b"secret of b"


def body(watch: Watch) -> bytes | None:
    return None if watch.value is None else watch.value.body


def stores(server: Server) -> list[str]:
    """The names that the server keeps a store for."""
    return sorted(server._own)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


def test_each_name_gets_only_its_own_value() -> None:
    async def test() -> None:
        server = Server(name_stores=NameStores())
        server.put("sync", A_SECRET, name="a")
        server.put("sync", B_SECRET, name="b")
        async with network(server) as net:
            a, b = net.peer(Peer()), net.peer(Peer())
            of_a, of_b = a.watch("sync"), b.watch("sync")
            await net.join(server, "a", a)
            await net.join(server, "b", b)
            assert (await of_a.get()).body == A_SECRET
            assert (await of_b.get()).body == B_SECRET

            server.put("sync", b"new secret of b", name="b")
            await until(lambda: body(of_b) == b"new secret of b")
            assert body(of_a) == A_SECRET

    run(test)


def test_a_key_of_another_name_is_no_value_and_nothing_arrives_for_it() -> None:
    async def test() -> None:
        server = Server(name_stores=NameStores())
        async with network(server) as net:
            a, b = net.peer(Peer()), net.peer(Peer())
            await net.join(server, "a", a)
            await net.join(server, "b", b)
            of_b = b.watch("sync/b")
            spy = a.watch("sync/b")  # a key that only b has
            never = a.watch("nobody-has-this")
            first, same = await spy.get(), await never.get()
            # The same answer as for a key that no name has: no value, version 0.
            assert (first.body, first.version) == (same.body, same.version) == (None, 0)

            server.put("sync/b", B_SECRET, name="b")
            server.put("sync/b", B_SECRET + b"2", name="b")
            await until(lambda: body(of_b) == B_SECRET + b"2")
            server.remove("sync/b", name="b")
            await until(lambda: body(of_b) is None)
            await asyncio.sleep(0.02)
            assert spy.value is first  # no VALUE arrived for a: not a value, not a version
            assert spy.live

    run(test)


def test_the_versions_of_a_name_do_not_count_the_changes_of_another_name() -> None:
    async def test() -> None:
        server = Server(name_stores=NameStores())
        for count in range(5):
            assert server.put("sync", b"%d" % count, name="b") == count + 1
        assert server.put("sync", A_SECRET, name="a") == 1
        async with network(server) as net:
            a = net.peer(Peer())
            await net.join(server, "a", a)
            value = await a.watch("sync").get()
            assert (value.body, value.version) == (A_SECRET, 1)

    run(test)


def test_a_name_gets_its_own_value_after_a_reconnect() -> None:
    async def test() -> None:
        server = Server(name_stores=NameStores())
        server.put("sync", A_SECRET, name="a")
        server.put("sync", B_SECRET, name="b")
        async with network(server) as net:
            a, b = net.peer(Peer()), net.peer(Peer())
            of_a, of_b = a.watch("sync"), b.watch("sync")
            first = await net.join(server, "a", a)
            await net.join(server, "b", b)
            await of_a.get()
            await first.end()
            await until(lambda: not of_a.live)

            server.put("sync", b"a, while it was away", name="a")
            assert "a" not in server.connected
            await net.join(server, "a", a)
            await until(lambda: of_a.live)
            assert body(of_a) == b"a, while it was away"
            assert body(of_b) == B_SECRET

            # A new process that takes the name gets the values of the name, and no others.
            other = net.peer(Peer())
            taken = other.watch("sync")
            await net.join(server, "a", other)
            assert (await taken.get()).body == b"a, while it was away"

    run(test)


def test_after_a_remove_a_name_has_no_value_and_the_other_keeps_its_own() -> None:
    async def test() -> None:
        server = Server(name_stores=NameStores())
        async with network(server) as net:
            a, b = net.peer(Peer()), net.peer(Peer())
            of_a, of_b = a.watch("sync"), b.watch("sync")
            await net.join(server, "a", a)
            await net.join(server, "b", b)
            assert (await of_a.get()).body is None  # the watch came before the first put
            server.put("sync", A_SECRET, name="a")
            server.put("sync", B_SECRET, name="b")
            await until(lambda: body(of_a) == A_SECRET and body(of_b) == B_SECRET)

            version = server.remove("sync", name="a")
            await until(lambda: body(of_a) is None)
            assert of_a.value is not None
            assert of_a.value.version == version == 2
            assert body(of_b) == B_SECRET

            server.put("sync", b"again", name="a")  # the store of a connected name is kept
            await until(lambda: body(of_a) == b"again")
            assert of_a.value.version == 3

            assert server.remove_all("b") == 1
            await until(lambda: body(of_b) is None)
            assert body(of_a) == b"again"
            assert server.names_with_values == ("a",)

    run(test)


def test_a_shared_key_is_read_by_every_name_and_takes_no_name() -> None:
    async def test() -> None:
        server = Server(
            name_stores=NameStores(shared_keys=frozenset({"motd"})), presence_key="connected"
        )
        assert server.put("motd", b"hello") == 2  # the shared store has the presence key too
        with pytest.raises(ValueError, match="shared key"):
            server.put("motd", b"mine", name="a")
        with pytest.raises(ValueError, match="shared key"):
            server.remove("connected", name="a")
        with pytest.raises(ValueError, match="key by name"):
            server.put("sync", b"for all")
        with pytest.raises(ValueError, match="key by name"):
            server.remove("sync")
        assert server.names_with_values == ()
        assert stores(server) == []

        async with network(server) as net:
            a, b = net.peer(Peer()), net.peer(Peer())
            await net.join(server, "a", a)
            await net.join(server, "b", b)
            server.put("sync", A_SECRET, name="a")
            for peer in (a, b):
                assert (await peer.watch("motd").get()).body == b"hello"
            names = b.watch("connected")
            await until(lambda: body(names) == json.dumps(["a", "b"]).encode())
            assert (await a.watch("sync").get()).body == A_SECRET
            assert (await b.watch("sync").get()).body is None

            server.remove("motd")
            assert (await a.watch("motd").get()).body is None

    run(test)


def test_a_value_waits_for_a_name_that_has_not_connected() -> None:
    async def test() -> None:
        server = Server(name_stores=NameStores())
        assert server.put("sync", A_SECRET, name="later") == 1
        assert server.names_with_values == ("later",)
        assert not kept(server, "later")  # a value makes no Peer
        async with network(server) as net:
            later = net.peer(Peer())
            await net.join(server, "later", later)
            assert (await later.watch("sync").get()).body == A_SECRET

    run(test)


def test_max_names_limits_the_names_that_have_a_value() -> None:
    server = Server(name_stores=NameStores(max_names=2))
    server.put("sync", b"1", name="a")
    server.put("sync", b"2", name="b")
    with pytest.raises(ValueError, match="max_names"):
        server.put("sync", b"3", name="c")
    assert stores(server) == ["a", "b"]
    server.put("more", b"4", name="a")  # a name that has a value takes no new place

    assert server.remove("sync", name="b") == 2
    assert stores(server) == ["a"]  # a store with no value and no Peer is dropped
    server.put("sync", b"3", name="c")
    assert server.names_with_values == ("a", "c")
    assert server.remove_all("a") == 2
    assert server.remove_all("a") == 0
    server.put("sync", b"5", name="b")
    assert server.names_with_values == ("b", "c")


def test_the_limits_of_one_name_refuse_a_put_and_keep_nothing() -> None:
    server = Server(name_stores=NameStores(max_keys=1, max_bytes=16, max_value=8))
    with pytest.raises(ValueError, match="max_value"):
        server.put("sync", b"123456789", name="a")
    with pytest.raises(ValueError, match="max_bytes"):
        server.put("a-key-of-ten-bytes", b"1", name="a")
    assert stores(server) == []
    server.put("sync", b"1", name="a")
    with pytest.raises(ValueError, match="max_keys"):
        server.put("other", b"2", name="a")
    server.put("sync", b"1", name="b")  # the limits count for each name


def test_a_refused_put_takes_no_place_of_max_names() -> None:
    server = Server(name_stores=NameStores(max_names=1, max_value=1))
    with pytest.raises(ValueError, match="max_value"):
        server.put("sync", b"too long", name="a")
    server.put("sync", b"1", name="b")


def test_a_store_with_no_value_goes_away_with_the_peer_of_its_name() -> None:
    async def test() -> None:
        server = Server(name_stores=NameStores())
        async with network(server) as net:
            a = net.peer(Peer())
            connection = await net.join(server, "a", a)
            assert stores(server) == ["a"]
            server.put("sync", A_SECRET, name="a")
            server.remove_all("a")
            assert stores(server) == ["a"]  # its Peer reads it
            await connection.end()
            await net.join(server, "b", net.peer(Peer()))  # a connection drops idle Peers
            assert not kept(server, "a")
            assert stores(server) == ["b"]

    run(test)


def test_a_value_stays_when_the_peer_of_its_name_is_dropped() -> None:
    async def test() -> None:
        server = Server(name_stores=NameStores())
        async with network(server) as net:
            connection = await net.join(server, "a", net.peer(Peer()))
            server.put("sync", A_SECRET, name="a")
            await connection.end()
            await net.join(server, "b", net.peer(Peer()))
            assert not kept(server, "a")
            assert server.names_with_values == ("a",)
            again = net.peer(Peer())
            await net.join(server, "a", again)
            value = await again.watch("sync").get()
            assert (value.body, value.version) == (A_SECRET, 1)

    run(test)


def test_names_of_one_party_do_not_share_their_values() -> None:
    async def test() -> None:
        server = Server(name_stores=NameStores(), party_of=lambda name: name.split("-")[0])
        server.put("sync", A_SECRET, name="api-1")
        async with network(server) as net:
            one, two = net.peer(Peer()), net.peer(Peer())
            await net.join(server, "api-1", one)
            await net.join(server, "api-2", two)
            assert (await one.watch("sync").get()).body == A_SECRET
            assert (await two.watch("sync").get()).body is None

    run(test)


def test_a_server_without_name_stores_takes_no_name() -> None:
    server = Server(store=Store())
    with pytest.raises(RuntimeError, match="name_stores"):
        server.put("sync", b"1", name="a")
    with pytest.raises(RuntimeError, match="name_stores"):
        server.remove("sync", name="a")
    with pytest.raises(RuntimeError, match="name_stores"):
        server.remove_all("a")
    assert server.names_with_values == ()
    assert server.put("sync", b"1") == 1


def test_remove_for_a_name_with_no_value_changes_nothing() -> None:
    server = Server(name_stores=NameStores())
    assert server.remove("sync", name="a") == 0
    assert stores(server) == []
    with pytest.raises(ValueError, match="a key is"):
        server.remove("", name="a")
    with pytest.raises(ValueError, match="a key is"):
        server.put("", b"1")
    assert server.store is None


def test_name_stores_checks_its_limits() -> None:
    with pytest.raises(ValueError, match="negative"):
        NameStores(max_names=-1)
    with pytest.raises(ValueError, match="a key is"):
        NameStores(shared_keys=frozenset({""}))
    with pytest.raises(ValueError, match="max_length"):
        Server(name_stores=NameStores(max_value=2048), config=Config(max_length=1024))


@pytest.mark.parametrize("keys", ["motd", b"motd"])
def test_shared_keys_is_not_one_str_or_bytes(keys: Any) -> None:
    # frozenset("motd") would be the keys m, o, t and d.
    with pytest.raises(TypeError, match="shared_keys is a set of keys"):
        NameStores(shared_keys=keys)


@pytest.mark.parametrize("keys", [["motd", 1], [b"motd"], {None}])
def test_a_shared_key_is_a_str(keys: Any) -> None:
    with pytest.raises(TypeError, match="a shared key is a str"):
        NameStores(shared_keys=keys)


def test_shared_keys_takes_a_list_or_a_tuple_of_keys() -> None:
    keys: Any = ["motd", "news"]
    assert NameStores(shared_keys=keys).shared_keys == frozenset({"motd", "news"})
    assert NameStores(shared_keys=frozenset({"motd"})).shared_keys == frozenset({"motd"})


@pytest.mark.parametrize("name", [b"node-1", 0, ("node-1",)])
def test_a_name_that_is_not_a_str_is_refused_and_keeps_nothing(name: Any) -> None:
    server = Server(name_stores=NameStores())
    server.put("sync", b"1", name="node-1")
    with pytest.raises(TypeError, match="a name is a str"):
        server.put("sync", b"2", name=name)
    with pytest.raises(TypeError, match="a name is a str"):
        server.remove("sync", name=name)
    with pytest.raises(TypeError, match="a name is a str"):
        server.remove_all(name)
    assert stores(server) == ["node-1"]
    assert server.names_with_values == ("node-1",)


def test_a_name_that_is_not_a_str_is_refused_without_name_stores() -> None:
    server = Server(store=Store())
    bad: Any = b"node-1"
    with pytest.raises(TypeError, match="a name is a str"):
        server.put("sync", b"1", name=bad)
    with pytest.raises(TypeError, match="a name is a str"):
        server.remove_all(bad)
