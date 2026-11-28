"""``Server(presence_key=...)``: the names with a connection, as a value that parties watch."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from rulfo import Config, Peer, Server, Store, Watch
from rulfo.testing import memory_pair
from test_link_check import QUICK, Mutable
from test_peer_asyncio import run, until
from test_server import network

KEY = "rulfo/connected"


def names(watch: Watch) -> list[str] | None:
    value = watch.value
    if value is None or value.body is None:
        return None
    return json.loads(value.body)


def listed(server: Server) -> list[str]:
    assert server.store is not None
    value = server.store.get(KEY)
    assert value.body is not None
    return json.loads(value.body)


def test_a_party_sees_who_is_connected_come_and_go() -> None:
    async def test() -> None:
        server = Server(presence_key=KEY)
        assert listed(server) == []
        async with network(server) as net:
            first = net.peer(Peer())
            watch = first.watch(KEY)
            await net.join(server, "b", first)
            await until(lambda: names(watch) == ["b"])
            second = await net.join(server, "a", net.peer(Peer()))
            await until(lambda: names(watch) == ["a", "b"])
            await second.end()
            await until(lambda: names(watch) == ["b"])

    run(test)


def test_a_name_is_listed_only_once_its_connection_can_be_used() -> None:
    async def test() -> None:
        server = Server(presence_key=KEY)
        _, far = memory_pair()  # the other side never sends its first bytes
        serving = asyncio.create_task(server.serve("half", far))
        await asyncio.sleep(0.02)
        assert listed(server) == []
        await server.aclose()
        await asyncio.gather(serving, return_exceptions=True)

    run(test)


def test_a_second_connection_with_a_name_keeps_it_listed() -> None:
    async def test() -> None:
        server = Server(presence_key=KEY)
        async with network(server) as net:
            first = await net.join(server, "a", net.peer(Peer()))
            await net.join(server, "a", net.peer(Peer()))
            await first.served
            await until(lambda: listed(server) == ["a"])

    run(test)


def test_a_silent_party_leaves_the_list() -> None:
    async def test() -> None:
        server = Server(presence_key=KEY, config=QUICK)
        watcher, quiet = Peer(config=QUICK), Peer(config=QUICK)
        watch = watcher.watch(KEY)
        tasks: list[asyncio.Task[None]] = []
        near = None
        try:
            for name, peer in (("watcher", watcher), ("quiet", quiet)):
                one, two = memory_pair()
                if name == "quiet":
                    near = one = Mutable(one)
                tasks.append(asyncio.create_task(peer.serve(one)))
                tasks.append(asyncio.create_task(server.serve(name, two)))
            await until(lambda: names(watch) == ["quiet", "watcher"])
            assert near is not None
            near.loses = True  # nothing of it arrives any more, and nothing closes
            await until(lambda: names(watch) == ["watcher"])
        finally:
            for peer in (watcher, quiet):
                await peer.aclose()
            await server.aclose()
            await asyncio.gather(*tasks, return_exceptions=True)

    run(test)


def test_aclose_empties_the_list() -> None:
    async def test() -> None:
        server = Server(presence_key=KEY)
        async with network(server) as net:
            await net.join(server, "a", net.peer(Peer()))
            await server.aclose()
            assert listed(server) == []

    run(test)


def test_a_server_without_a_presence_key_writes_nothing() -> None:
    async def test() -> None:
        assert Server().store is None
        store = Store()
        server = Server(store=store)
        async with network(server) as net:
            await net.join(server, "a", net.peer(Peer()))
            assert store.get(KEY).body is None

    run(test)


def test_a_given_store_gets_the_list() -> None:
    store = Store()
    assert Server(store=store, presence_key=KEY).store is store
    assert store.get(KEY).body == b"[]"


def test_more_names_than_a_value_takes_are_logged_and_the_server_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def test() -> None:
        server = Server(presence_key=KEY, store=Store(max_value=8))
        async with network(server) as net:
            client = net.peer(Peer())
            await net.join(server, "a long name", client)
            assert server.connected == ("a long name",)
            assert listed(server) == []

    with caplog.at_level(logging.ERROR, logger="rulfo"):
        run(test)
    assert "out of date" in caplog.text


def test_an_empty_presence_key_is_refused() -> None:
    with pytest.raises(ValueError, match="key"):
        Server(presence_key="")


def test_the_store_that_the_server_makes_fits_a_small_max_length() -> None:
    server = Server(config=Config(max_length=64 * 1024), presence_key=KEY)
    assert server.store is not None
    assert server.store.max_value == 64 * 1024


def test_many_parties_that_leave_at_once_write_the_list_once() -> None:
    async def test() -> None:
        server = Server(presence_key=KEY)
        async with network(server) as net:
            for number in range(5):
                await net.join(server, f"p{number}", net.peer(Peer()))
            await until(lambda: len(listed(server)) == 5)
            assert server.store is not None
            before = server.store.version
            await server.aclose()
            await until(lambda: listed(server) == [])
            assert server.store.version == before + 1

    run(test)
