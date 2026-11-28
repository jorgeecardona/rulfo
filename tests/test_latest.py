"""``latest`` in ``Peer`` and ``Server``: ``put``, ``remove`` and ``watch`` on asyncio.

``test_peer_state_latest.py`` has the same rules without asyncio, and
``test_latest_conformance.py`` replays the model.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import AsyncGenerator

import pytest

from links import frames
from rulfo import (
    CallError,
    Config,
    Peer,
    PeerClosed,
    ProtocolError,
    Request,
    Server,
    Silent,
    Store,
    StreamStalled,
    Transport,
    Value,
    Watch,
)
from rulfo.testing import memory_pair
from test_link_check import OLD_CLOCK, OLD_PREFACE
from test_peer_asyncio import echo, run, until
from test_server import kept, network

KIB = 1024
NO_PING = Config(ping=0)
# A small send buffer: one value of 100 KiB is more than it.
SMALL = Config(ping=0, send_buffer=64 * KIB)
BIG = bytes(100 * KIB)
HEADER = 32
WATCH, VALUE, UNWATCH = 0x10, 0x11, 0x12


class Valve:
    """A transport whose ``send`` waits while it is shut, and can be slow."""

    def __init__(self, inner: Transport, delay: float = 0) -> None:
        self.inner = inner
        self.open = asyncio.Event()
        self.open.set()
        self.delay = delay

    async def send(self, data: bytes) -> None:
        await self.open.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        await self.inner.send(data)

    async def recv(self) -> bytes:
        return await self.inner.recv()

    async def close(self) -> None:
        await self.inner.close()


class Pair:
    """A holder and a watcher ``Peer``. The holder sends through a ``Valve``."""

    def __init__(
        self,
        holder: Config = NO_PING,
        watcher: Config = NO_PING,
        store: Store | None = None,
    ) -> None:
        self.store = Store() if store is None else store  # an empty store is falsy
        self.holder = Peer(handlers={"echo": echo}, config=holder, store=self.store)
        self.watcher = Peer(config=watcher)
        self.tasks: list[asyncio.Task[None]] = []
        self.valve = Valve(memory_pair()[0])
        self.near: Transport = self.valve

    async def connect(self, delay: float = 0) -> None:
        self.near, far = memory_pair()
        self.valve = Valve(far, delay)
        self.tasks = [
            asyncio.create_task(self.watcher.serve(self.near)),
            asyncio.create_task(self.holder.serve(self.valve)),
        ]
        await self.watcher.wait_connected()
        await self.holder.wait_connected()

    async def disconnect(self) -> list[BaseException | None]:
        await self.near.close()
        return await asyncio.gather(*self.tasks, return_exceptions=True)


@contextlib.asynccontextmanager
async def paired(
    holder: Config = NO_PING, watcher: Config = NO_PING, store: Store | None = None
) -> AsyncGenerator[Pair]:
    pair = Pair(holder, watcher, store)
    await pair.connect()
    try:
        yield pair
    finally:
        await pair.watcher.aclose()
        await pair.holder.aclose()
        await asyncio.gather(*pair.tasks, return_exceptions=True)


def held(peer: Peer) -> int:
    """The bytes that ``peer`` keeps to send."""
    return peer._buffered()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


def watched(peer: Peer) -> int:
    """The watches that ``peer`` keeps for the other side."""
    return peer._state.watched  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


def listeners(store: Store) -> int:
    return len(store._listeners)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


def version(watch: Watch) -> int:
    return -1 if watch.value is None else watch.value.version


# --- the values ---------------------------------------------------------------


def test_a_watch_gets_the_value_of_now_and_then_each_change() -> None:
    async def test() -> None:
        async with paired() as pair:
            assert pair.holder.put("k", b"one") == 1
            watch = pair.watcher.watch("k")
            assert (watch.key, watch.value, watch.live) == ("k", None, False)
            assert await watch.get() == Value("k", b"one", 1)
            assert watch.live
            assert pair.holder.put("k", b"two") == 2
            await until(lambda: version(watch) == 2)
            assert await watch.get() == Value("k", b"two", 2)
            assert pair.holder.remove("k") == 3
            await until(lambda: version(watch) == 3)
            assert watch.value == Value("k", None, 3)  # "no value" is a value of the watch
            assert pair.holder.remove("k") == 3  # nothing to remove: no new version
            assert pair.holder.put("k", b"back") == 4
            await until(lambda: version(watch) == 4)
            watch.close()
            await until(lambda: watched(pair.holder) == 0)
            assert pair.watcher.idle

    run(test)


def test_a_key_that_never_had_a_value_gives_no_value_at_once() -> None:
    async def test() -> None:
        async with paired() as pair:
            pair.holder.put("other", b"x")
            watch = pair.watcher.watch("k")
            assert await watch.get() == Value("k", None, 1)
            assert watch.live

    run(test)


def test_both_sides_can_hold_and_watch() -> None:
    async def test() -> None:
        left = Peer(config=NO_PING, store=Store())
        right = Peer(config=NO_PING, store=Store())
        near, far = memory_pair()
        tasks = [asyncio.create_task(left.serve(near)), asyncio.create_task(right.serve(far))]
        left.put("from-left", b"l")
        right.put("from-right", b"r")
        there, here = left.watch("from-right"), right.watch("from-left")
        assert (await there.get()).body == b"r"
        assert (await here.get()).body == b"l"
        await left.aclose()
        await right.aclose()
        await asyncio.gather(*tasks)

    run(test)


def test_put_without_a_store_raises_and_such_a_peer_offers_no_values() -> None:
    async def test() -> None:
        peer, server = Peer(), Server()
        for call in (peer.put, server.put):
            with pytest.raises(RuntimeError, match="no store"):
                call("k", b"x")
        for removing in (peer.remove, server.remove):
            with pytest.raises(RuntimeError, match="no store"):
                removing("k")
        assert peer.store is None
        assert server.store is None
        for holder, bits in ((Peer(), 0b1011), (Peer(store=Store()), 0b1111)):
            near, far = memory_pair()
            task = asyncio.create_task(holder.serve(near))
            assert (await far.recv())[6] == bits
            await holder.aclose()
            await task

    run(test)


def test_a_store_larger_than_the_frames_is_refused() -> None:
    config = Config(max_length=1000)
    with pytest.raises(ValueError, match="max_value"):
        Peer(config=config, store=Store())
    with pytest.raises(ValueError, match="max_value"):
        Server(config=config, store=Store())
    Server(config=config, store=Store(max_value=1000))


def test_put_refuses_what_the_store_refuses() -> None:
    async def test() -> None:
        async with paired(store=Store(max_value=10)) as pair:
            watch = pair.watcher.watch("k")
            await watch.get()
            with pytest.raises(ValueError, match="max_value"):
                pair.holder.put("k", bytes(11))
            with pytest.raises(ValueError, match="key"):
                pair.holder.put("", b"x")
            with pytest.raises(ValueError, match="KEY"):
                pair.watcher.watch("")
            assert pair.store.version == 0
            assert pair.watcher._state.open_watches == 1  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    run(test)


# --- a watcher that is slow ---------------------------------------------------


def test_put_never_waits_and_a_stalled_watcher_costs_one_value() -> None:
    async def test() -> None:
        assert not inspect.iscoroutinefunction(Peer.put)
        assert not inspect.iscoroutinefunction(Server.remove)
        async with paired(holder=SMALL) as pair:
            watch = pair.watcher.watch("k")
            await watch.get()
            pair.valve.open.clear()  # the transport of the holder takes nothing more
            most = 0
            for _ in range(200):
                pair.holder.put("k", BIG)  # returns: it is not a coroutine
                await asyncio.sleep(0)
                most = max(most, held(pair.holder))
            assert most == HEADER + len(BIG)  # one value, not 200
            assert not any(task.done() for task in pair.tasks)
            pair.valve.open.set()
            await until(lambda: version(watch) == 200)
            assert watch.live

    run(test)


def test_values_that_change_all_the_time_do_not_hold_back_a_reply() -> None:
    async def test() -> None:
        async with paired(holder=SMALL) as pair:
            watches = [pair.watcher.watch(f"k{n}") for n in range(4)]
            await pair.disconnect()
            await pair.connect(delay=0.002)  # a slow link: values wait for room

            async def change() -> None:
                while True:
                    for n in range(4):
                        pair.holder.put(f"k{n}", BIG)
                    await asyncio.sleep(0.001)

            changing = asyncio.create_task(change())
            try:
                for watch in watches:
                    await watch.get()
                for _ in range(3):
                    result = await pair.watcher.request("echo", b"x", timeout=5)
                    assert result.one() == b"x"
            finally:
                changing.cancel()
                await asyncio.gather(changing, return_exceptions=True)

    run(test)


def test_one_value_above_the_send_buffer_does_not_end_the_connection() -> None:
    """The limit of ``Overloaded`` counts the one value that the pump can add."""

    async def test() -> None:
        tight = Config(ping=0, send_buffer=0, max_length=4096, replay_bytes=0)
        async with paired(holder=tight, store=Store(max_value=4096)) as pair:
            pair.valve.open.clear()
            pair.holder.put("k", bytes(4096))
            watch = pair.watcher.watch("k")
            await until(lambda: held(pair.holder) == HEADER + 4096)
            assert not any(task.done() for task in pair.tasks)
            pair.valve.open.set()
            assert (await watch.get()).body == bytes(4096)

    run(test)


def test_a_party_that_does_not_read_stops_no_other_party() -> None:
    async def test() -> None:
        store = Store()
        server = Server(handlers={"echo": echo}, config=SMALL, store=store)
        slow, quick = Peer(config=NO_PING), Peer(handlers={"echo": echo}, config=NO_PING)
        near, far = memory_pair()
        valve = Valve(far)
        async with network(server) as net:
            net.peers += [slow, quick]
            net.tasks += [
                asyncio.create_task(slow.serve(near)),
                asyncio.create_task(server.serve("slow", valve)),
            ]
            await net.join(server, "quick", quick)
            behind, ahead = slow.watch("k"), quick.watch("k")
            server.put("k", b"first")
            await behind.get()
            await ahead.get()
            valve.open.clear()
            party = server._parties["slow"].peer  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            for _ in range(50):
                at = server.put("k", BIG)
                await until(lambda at=at: version(ahead) == at)  # each one, with no wait
                assert held(party) <= HEADER + len(BIG)
            assert version(behind) == 1
            assert (await quick.request("echo", b"x", timeout=5)).one() == b"x"
            assert (await server.request("quick", "echo", b"y", timeout=5)).one() == b"y"
            valve.open.set()
            await until(lambda: version(behind) == store.version)

    run(test)


def test_a_slow_loop_skips_values_and_ends_on_the_newest() -> None:
    async def test() -> None:
        async with paired() as pair:
            watch = pair.watcher.watch("k")
            got: list[int] = []

            async def read() -> None:
                async for value in watch:
                    got.append(value.version)
                    if value.version == 100:
                        return
                    await asyncio.sleep(0.02)

            reading = asyncio.create_task(read())
            for _ in range(100):
                pair.holder.put("k", b"x")
                await asyncio.sleep(0.001)
            await reading
            assert got == sorted(set(got))  # versions go up, none twice
            assert got[-1] == 100
            assert len(got) < 50

    run(test)


def test_a_watch_that_is_never_read_keeps_one_value_and_stops_nothing() -> None:
    async def test() -> None:
        async with paired() as pair:
            watch = pair.watcher.watch("k")
            for _ in range(300):
                pair.holder.put("k", BIG)
                await asyncio.sleep(0)
            await until(lambda: version(watch) == 300)
            assert (await pair.watcher.request("echo", b"x", timeout=5)).one() == b"x"
            assert held(pair.watcher) == 0

    run(test)


def test_a_value_above_max_value_of_the_watcher_ends_the_connection() -> None:
    async def test() -> None:
        async with paired(watcher=Config(ping=0, max_value=10)) as pair:
            watch = pair.watcher.watch("k")
            await watch.get()
            pair.holder.put("k", bytes(11))
            with pytest.raises(ProtocolError, match="RF_ERR_LENGTH"):
                await pair.tasks[0]
            assert not watch.live
            assert watch.value == Value("k", None, 0)

    run(test)


# --- many watches, and a holder that refuses -----------------------------------


def test_each_of_many_watches_gets_the_value_of_its_key() -> None:
    async def test() -> None:
        many = Config(ping=0, max_watches=300, max_watched=300, send_buffer=4 * KIB)
        async with paired(holder=many, watcher=many) as pair:
            for n in range(300):
                pair.holder.put(f"k{n}", bytes(100) + n.to_bytes(2, "big"))
            watches = [pair.watcher.watch(f"k{n}") for n in range(300)]
            with pytest.raises(CallError, match="RF_ERR_FULL"):
                pair.watcher.watch("one-more")
            most = 0
            for n, watch in enumerate(watches):
                assert (await watch.get()).body == bytes(100) + n.to_bytes(2, "big")
                most = max(most, held(pair.holder))
            assert most <= 4 * KIB + HEADER + 102
            for n in range(0, 300, 7):
                pair.holder.put(f"k{n}", b"new")
            await until(lambda: all(w.value == pair.store.get(w.key) for w in watches))
            watches[0].close()
            assert (await pair.watcher.watch("k1").get()).version == 2
            assert watched(pair.holder) == 300

    run(test)


def test_a_watch_above_the_limit_of_the_holder_is_refused() -> None:
    async def test() -> None:
        async with paired(holder=Config(ping=0, max_watched=1)) as pair:
            pair.holder.put("k", b"x")
            await pair.disconnect()
            first, second = pair.watcher.watch("k"), pair.watcher.watch("k")
            waiting = asyncio.create_task(second.get())  # it waits when the refusal arrives
            await asyncio.sleep(0.01)
            await pair.connect()
            assert (await first.get()).body == b"x"
            with pytest.raises(CallError, match="refused"):
                await waiting
            with pytest.raises(CallError, match="refused"):
                await second.get()
            with pytest.raises(CallError, match="refused"):
                await anext(second)
            assert (second.value, second.live) == (None, False)
            second.close()  # nothing more to do, and no error
            first.close()
            assert pair.watcher.idle
            await pair.disconnect()
            await pair.connect()
            await asyncio.sleep(0.02)
            assert watched(pair.holder) == 0  # rule 13: a refused watch is not sent again

    run(test)


# --- reconnect, takeover, close -------------------------------------------------


def test_a_watch_is_not_live_without_a_connection_and_gets_the_newest_after() -> None:
    async def test() -> None:
        async with paired() as pair:
            pair.holder.put("k", b"one")
            watch = pair.watcher.watch("k")
            await watch.get()
            assert await pair.disconnect() == [None, None]
            assert (watch.live, watch.value) == (False, Value("k", b"one", 1))
            pair.holder.put("k", b"two")
            pair.holder.put("k", b"three")
            waiting = asyncio.create_task(watch.get())
            await asyncio.sleep(0.02)
            assert not waiting.done()  # it waits for a connection: no error, and no old value
            await pair.connect()
            assert await waiting == Value("k", b"three", 3)
            assert watch.live
            assert watched(pair.holder) == 1

    run(test)


def test_a_loop_gets_the_value_again_after_a_reconnect() -> None:
    async def test() -> None:
        async with paired() as pair:
            pair.holder.put("k", b"one")
            watch = pair.watcher.watch("k")
            assert await anext(watch) == Value("k", b"one", 1)
            await pair.disconnect()
            waiting = asyncio.create_task(anext(watch))
            await asyncio.sleep(0.02)
            assert not waiting.done()
            await pair.connect()
            assert await waiting == Value("k", b"one", 1)

    run(test)


def test_a_holder_that_restarts_gives_its_value_also_with_a_lower_version() -> None:
    async def test() -> None:
        watcher = Peer(config=NO_PING)
        old = Peer(config=NO_PING, store=Store())
        for _ in range(5):
            old.put("k", b"old")
        near, far = memory_pair()
        tasks = [asyncio.create_task(watcher.serve(near)), asyncio.create_task(old.serve(far))]
        watch = watcher.watch("k")
        assert (await watch.get()).version == 5
        await old.aclose()
        await until(lambda: not watcher.connected)
        new = Peer(config=NO_PING, store=Store())
        new.put("k", b"new")
        near, far = memory_pair()
        tasks += [asyncio.create_task(watcher.serve(near)), asyncio.create_task(new.serve(far))]
        await until(lambda: watch.live)
        assert await watch.get() == Value("k", b"new", 1)
        await watcher.aclose()
        await new.aclose()
        await asyncio.gather(*tasks)

    run(test)


def test_a_second_connection_with_the_same_name_takes_the_watches_over() -> None:
    async def test() -> None:
        store = Store()
        server = Server(config=NO_PING, store=store)
        first = Peer(config=NO_PING, store=Store())
        second = Peer(config=NO_PING, store=Store())
        first.put("who", b"first")
        second.put("who", b"second")
        async with network(server) as net:
            net.peers += [first, second]
            one = await net.join(server, "a", first)
            mine = first.watch("k")
            server.put("k", b"one")
            await mine.get()
            who = server.watch("a", "who")  # the server watches a key of the name, too
            assert await who.get() == Value("who", b"first", 1)
            party = server._parties["a"].peer  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            yours = second.watch("k")
            await net.join(server, "a", second)
            await one.served  # the first call of serve returns
            assert (await yours.get()).version == 1
            # Another process, another store: the first value of a connection is taken
            # whatever its version.
            await until(lambda: who.value == Value("who", b"second", 1))
            await until(lambda: not mine.live)
            waiting = asyncio.create_task(mine.get())
            server.put("k", b"two")
            await until(lambda: version(yours) == 2)
            assert version(mine) == 1
            assert not waiting.done()  # it waits for its connection, with no error
            assert watched(party) == 1  # only the watch of the connection of now
            assert listeners(store) == 1
            await net.join(server, "a", first)  # and back
            assert (await waiting).version == 2
            await until(lambda: not yours.live)
            await until(lambda: who.value == Value("who", b"first", 1))
            assert watched(party) == 1
        assert listeners(store) == 0  # aclose leaves nothing in the store

    run(test)


def test_aclose_ends_a_get_and_a_loop_that_wait() -> None:
    async def test() -> None:
        async with paired() as pair:
            await pair.disconnect()
            watch = pair.watcher.watch("k")
            getting = asyncio.create_task(watch.get())
            looping = asyncio.create_task(anext(watch))
            await asyncio.sleep(0.01)
            await pair.watcher.aclose()
            for waiting in (getting, looping):
                with pytest.raises(PeerClosed):
                    await waiting
            with pytest.raises(PeerClosed):
                await watch.get()
            with pytest.raises(PeerClosed):
                pair.watcher.watch("k")
            assert not watch.live
            assert pair.watcher.idle
            watch.close()

    run(test)


def test_aclose_of_a_server_ends_its_watches() -> None:
    async def test() -> None:
        server = Server(config=NO_PING)
        client = Peer(config=NO_PING, store=Store())
        async with network(server) as net:
            net.peers.append(client)
            early = server.watch("a", "k")  # before the name connected
            client.put("k", b"x")
            await net.join(server, "a", client)
            assert (await early.get()).body == b"x"
            waiting = asyncio.create_task(anext(server.watch("a", "none")))
            await asyncio.sleep(0.01)
            waiting.cancel()
            looping = asyncio.create_task(anext(early))
            assert await looping == Value("k", b"x", 1)
            looping = asyncio.create_task(anext(early))
            await asyncio.sleep(0.01)
            await server.aclose()
            with pytest.raises(PeerClosed):
                await looping
            with pytest.raises(PeerClosed):
                server.watch("a", "k")

    run(test)


def test_close_ends_a_loop_that_waits_and_fails_a_get_that_waits() -> None:
    async def test() -> None:
        async with paired() as pair:
            pair.holder.put("k", b"x")
            watch = pair.watcher.watch("k")
            got: list[Value] = []

            async def loop() -> None:
                async for value in watch:
                    got.append(value)
                    await asyncio.sleep(0)

            looping = asyncio.create_task(loop())
            await until(lambda: len(got) == 1)
            other = pair.watcher.watch("never-put-and-not-live-yet")
            pair.valve.open.clear()  # so that its answer does not arrive
            getting = asyncio.create_task(other.get())
            await asyncio.sleep(0.01)
            watch.close()
            other.close()
            watch.close()  # a second call does nothing
            await looping  # the loop ended: no exception
            with pytest.raises(CallError, match="closed"):
                await getting
            with pytest.raises(CallError, match="closed"):
                await watch.get()
            assert watch.value == Value("k", b"x", 1)  # the last value stays
            assert not watch.live
            pair.valve.open.set()
            await until(lambda: watched(pair.holder) == 0)
            pair.holder.put("k", b"later")
            await asyncio.sleep(0.02)
            assert version(watch) == 1  # nothing arrives after close

    run(test)


def test_a_cancelled_wait_loses_no_value_and_leaves_the_watch_open() -> None:
    async def test() -> None:
        async with paired() as pair:
            watch = pair.watcher.watch("k")
            assert await anext(watch) == Value("k", None, 0)
            for wait in (watch.get, lambda: anext(watch)):
                pair.valve.open.clear()
                pair.holder.put("k", b"x")
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(0.02):
                        await asyncio.gather(wait(), anext(watch))
                pair.valve.open.set()
                assert (await anext(watch)).version == pair.store.version
                assert (await watch.get()).version == pair.store.version
            assert pair.watcher._state.open_watches == 1  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    run(test)


def test_a_serve_cancelled_while_a_value_waits_for_room_loses_nothing() -> None:
    async def test() -> None:
        async with paired(holder=SMALL) as pair:
            watch, other = pair.watcher.watch("k"), pair.watcher.watch("j")
            await watch.get()
            await other.get()
            pair.valve.open.clear()
            pair.holder.put("k", BIG)
            await until(lambda: held(pair.holder) > 0)
            pair.holder.put("j", BIG)  # this one waits for room
            await asyncio.sleep(0.01)
            pair.tasks[1].cancel()
            with pytest.raises(asyncio.CancelledError):
                await pair.tasks[1]
            await pair.tasks[0]
            assert not pair.holder.connected
            assert held(pair.holder) == 0
            await pair.connect()
            assert (await watch.get()).version == 1
            assert (await other.get()).version == 2
            pair.holder.put("j", b"after")
            await until(lambda: version(other) == 3)

    run(test)


# --- Server: which Peer it keeps -------------------------------------------------


def test_a_server_keeps_a_party_with_a_watch_and_drops_an_idle_one() -> None:
    async def test() -> None:
        store = Store()
        server = Server(config=NO_PING, store=store)
        async with network(server) as net:
            watcher = net.peer(Peer(config=NO_PING))
            a = await net.join(server, "a", watcher)
            watch = watcher.watch("k")
            server.put("k", b"x")
            await watch.get()
            assert listeners(store) == 1
            await a.end()
            assert listeners(store) == 0  # the store keeps nothing of a party with no connection
            b = await net.join(server, "b", net.peer(Peer(config=NO_PING, store=Store())))
            assert not kept(server, "a")  # idle: the store of the server does not keep it
            mine = server.watch("b", "status")
            await b.end()
            await net.join(server, "c", net.peer(Peer(config=NO_PING)))
            assert kept(server, "b")  # the server watches a key of it
            mine.close()
            await net.join(server, "d", net.peer(Peer(config=NO_PING)))
            assert not kept(server, "b")

    run(test)


def test_a_watch_that_cannot_start_leaves_no_party() -> None:
    async def test() -> None:
        server = Server(config=NO_PING)
        with pytest.raises(ValueError, match="KEY"):
            server.watch("a", "")
        assert not kept(server, "a")
        await server.aclose()

    run(test)


# --- streams and the link check ---------------------------------------------------


def test_a_stream_that_stalls_delays_the_values_and_loses_none() -> None:
    async def numbers(request: Request) -> None:
        for n in range(int(request.body)):
            await request.reply(n.to_bytes(4, "big") + bytes(40_000))

    async def test() -> None:
        config = Config(stream_queue=2, stream_stall=0.1, send_buffer=64 * KIB, ping=0)
        store = Store()
        holder = Peer(handlers={"numbers": numbers, "echo": echo}, config=config, store=store)
        watcher = Peer(config=config)
        near, far = memory_pair()
        tasks = [asyncio.create_task(watcher.serve(near)), asyncio.create_task(holder.serve(far))]
        await watcher.wait_connected()
        watch = watcher.watch("k")
        await watch.get()
        async with watcher.stream("numbers", b"100", timeout=5) as replies:
            await anext(replies)
            for _ in range(20):  # while the watcher reads nothing: its stream is full
                holder.put("k", BIG)
                await asyncio.sleep(0.005)
                assert held(holder) <= 64 * KIB + HEADER + len(BIG) + 2 * (HEADER + 40_004)
            with pytest.raises(StreamStalled):
                await asyncio.gather(*(anext(replies) for _ in range(3)), asyncio.sleep(1))
        await until(lambda: version(watch) == 20)
        assert watch.live
        assert not any(task.done() for task in tasks)
        assert (await watcher.request("echo", b"x", timeout=5)).one() == b"x"
        await watcher.aclose()
        await holder.aclose()
        await asyncio.gather(*tasks)

    run(test)


def test_a_large_value_on_a_slow_link_is_not_closed_as_silent() -> None:
    """Each piece counts as heard: the value takes 4 times the silence limit to arrive."""

    async def test() -> None:
        checked = Config(ping=0.05, silence=0.25)
        large = bytes(1024 * KIB)  # 16 pieces of 64 KiB
        async with paired(holder=checked, watcher=checked) as pair:
            await pair.disconnect()
            await pair.connect(delay=0.06)
            await until(lambda: pair.watcher.checked and pair.holder.checked)
            pair.holder.put("k", large)
            watch = pair.watcher.watch("k")
            start = asyncio.get_running_loop().time()
            assert (await watch.get()).body == large
            assert asyncio.get_running_loop().time() - start > 0.9
            assert not any(task.done() for task in pair.tasks)

    run(test)


def test_a_value_cut_by_a_silent_close_starts_again_on_the_next_connection() -> None:
    async def test() -> None:
        checked = Config(ping=0.02, silence=0.1)
        large = bytes(1024 * KIB)
        async with paired(holder=checked, watcher=checked) as pair:
            await pair.disconnect()
            await pair.connect(delay=0.01)
            pair.holder.put("k", large)
            watch = pair.watcher.watch("k")
            await until(lambda: held(pair.holder) > 0)
            pair.valve.open.clear()  # the link delivers nothing more, in the middle of the value
            ended = await asyncio.gather(*pair.tasks, return_exceptions=True)
            assert isinstance(ended[0], Silent)
            assert (watch.value, watch.live) == (None, False)
            await pair.connect()
            assert (await watch.get()).body == large

    run(test)


# --- a side without the values bit --------------------------------------------------


async def old_side(far: Transport) -> None:
    """Sends what rulfo 0.1.14 sends first. 0.1.21 has one more bit, and no values bit."""
    await far.send(OLD_PREFACE + OLD_CLOCK)


async def sent_kinds(far: Transport) -> list[int]:
    """The kinds of the frames that wait on ``far``, without waiting for more."""
    data = b""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(0.05):
            while piece := await far.recv():
                data += piece
    return [frame[4] for frame in frames(data) if not frame.startswith(b"RULF")]


def test_a_side_without_the_values_bit_gets_no_frame_of_latest() -> None:
    async def test() -> None:
        peer = Peer(config=NO_PING, store=Store())
        near, far = memory_pair()
        serving = asyncio.create_task(peer.serve(near))
        watch = peer.watch("k")  # before the connection: nobody knows the other side yet
        waiting = asyncio.create_task(watch.get())
        await old_side(far)
        with pytest.raises(CallError, match="holds no values"):
            await waiting
        with pytest.raises(CallError, match="holds no values"):
            await anext(watch)
        assert (watch.value, watch.live) == (None, False)
        late = peer.watch("j")
        peer.put("k", b"x")
        late.close()
        watch.close()
        assert not {WATCH, VALUE, UNWATCH} & set(await sent_kinds(far))
        assert not serving.done()
        await peer.aclose()
        await serving

    run(test)


def test_a_watch_of_a_peer_without_a_store_raises_and_works_on_a_later_connection() -> None:
    async def test() -> None:
        watcher = Peer(config=NO_PING)
        plain = Peer(config=NO_PING)
        near, far = memory_pair()
        tasks = [asyncio.create_task(watcher.serve(near)), asyncio.create_task(plain.serve(far))]
        watch = watcher.watch("k")
        with pytest.raises(CallError, match="holds no values"):
            await watch.get()
        assert not any(task.done() for task in tasks)  # no protocol error
        await plain.aclose()
        await until(lambda: not watcher.connected)
        holder = Peer(config=NO_PING, store=Store())
        holder.put("k", b"x")
        near, far = memory_pair()
        tasks += [asyncio.create_task(watcher.serve(near)), asyncio.create_task(holder.serve(far))]
        assert (await watch.get()).body == b"x"  # the same watch, sent to a side that holds
        await watcher.aclose()
        await holder.aclose()
        await asyncio.gather(*tasks)

    run(test)
