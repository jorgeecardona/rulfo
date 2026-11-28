"""``Peer.stream``: replies one at a time, with a limited queue."""

from __future__ import annotations

import asyncio

import pytest

from rulfo import (
    Busy,
    Config,
    Outcome,
    Peer,
    PeerClosed,
    Request,
    Server,
    Stream,
    StreamStalled,
)
from rulfo.testing import memory_pair
from test_peer_asyncio import Gate, echo, run, until, wired

# Large replies and a small send buffer: one read brings few of them.
BODY = 40_000
SMALL = Config(stream_queue=2, stream_stall=0.1, send_buffer=64 * 1024)


async def numbers(request: Request) -> None:
    for n in range(int(request.body)):
        await request.reply(n.to_bytes(4, "big") + bytes(BODY))


def number(body: bytes) -> int:
    return int.from_bytes(body[:4], "big")


def waiting(peer: Peer) -> int:
    """The replies that the open requests of ``peer`` hold."""
    pending = peer._pending.values()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
    return sum(len(p.replies) for p in pending)


def test_every_reply_arrives_in_order_and_few_wait() -> None:
    async def test() -> None:
        async with wired({"numbers": numbers}, client=SMALL, server=SMALL) as wire:
            got: list[int] = []
            most = 0
            async with wire.client.stream("numbers", b"300", timeout=5) as replies:
                async for reply in replies:
                    got.append(number(reply.body))
                    await asyncio.sleep(0)
                    most = max(most, waiting(wire.client))
            assert got == list(range(300))
            assert replies.outcome is Outcome.COMPLETED
            assert most <= 8  # the queue, and the replies of one read
            assert wire.client.idle

    run(test)


def test_a_slow_program_that_goes_on_loses_nothing() -> None:
    async def test() -> None:
        async with wired({"numbers": numbers}, client=SMALL, server=SMALL) as wire:
            got: list[int] = []
            async with wire.client.stream("numbers", b"12", timeout=5) as replies:
                async for reply in replies:
                    got.append(number(reply.body))
                    await asyncio.sleep(0.04)  # 12 replies take 5 times the stall time
            assert got == list(range(12))
            assert replies.outcome is Outcome.COMPLETED

    run(test)


def test_a_slow_program_gets_the_many_replies_of_one_read() -> None:
    """One read brings more replies than the program takes in one stall time."""

    async def small(request: Request) -> None:
        for n in range(int(request.body)):
            await request.reply(n.to_bytes(4, "big"))
        await asyncio.sleep(0.5)  # the end is not in the same read

    async def test() -> None:
        async with wired({"small": small}, client=SMALL) as wire:
            got: list[int] = []
            async with wire.client.stream("small", b"60", timeout=5) as replies:
                async for reply in replies:
                    got.append(number(reply.body))
                    await asyncio.sleep(0.01)
            assert got == list(range(60))

    run(test)


def test_a_program_that_falls_further_behind_gets_stalled() -> None:
    async def endless(request: Request) -> None:
        while True:
            await request.reply(bytes(1000))

    async def take(replies: Stream, peer: Peer, held: list[int]) -> None:
        async for _ in replies:
            held.append(waiting(peer))
            await asyncio.sleep(0.02)  # 5 replies in a stall time, and a read brings 60

    async def test() -> None:
        async with wired({"endless": endless}, client=SMALL, server=SMALL) as wire:
            held: list[int] = []
            async with wire.client.stream("endless", timeout=8) as replies:
                with pytest.raises(StreamStalled):
                    await take(replies, wire.client, held)
            assert max(held) <= 2 + 2 * 66  # the queue, and two reads of 64 KiB
            assert wire.client.idle

    run(test)


def test_a_program_that_stops_taking_gets_stalled_and_the_peer_goes_on() -> None:
    async def test() -> None:
        async with wired({"numbers": numbers, "echo": echo}, client=SMALL, server=SMALL) as wire:
            async with wire.client.stream("numbers", b"100", timeout=5) as replies:
                assert number((await anext(replies)).body) == 0
                # The other request is answered only after the stream is dropped.
                other = await wire.client.request("echo", b"x", timeout=5)
                assert other.one() == b"x"
                with pytest.raises(StreamStalled):
                    await anext(replies)
                assert replies.outcome is None
            assert wire.client.idle

    run(test)


def test_a_full_queue_stops_the_reads() -> None:
    async def test() -> None:
        config = Config(stream_queue=2, stream_stall=5)
        async with (
            wired({"numbers": numbers}, client=config, server=SMALL) as wire,
            wire.client.stream("numbers", b"1000", timeout=5) as replies,
        ):
            await anext(replies)
            await asyncio.sleep(0.1)
            held = waiting(wire.client)
            assert 0 < held <= 8
            await asyncio.sleep(0.1)
            assert waiting(wire.client) == held

    run(test)


def test_leaving_the_block_drops_the_request() -> None:
    async def test() -> None:
        gate = Gate()
        async with wired({"gate": gate}) as wire:
            async with wire.client.stream("gate", timeout=60) as replies:
                assert (await anext(replies)).body == b"first"  # before the request ends
                assert replies.outcome is None
            assert wire.client.idle
            with pytest.raises(RuntimeError, match="ended"):
                await anext(replies)
            async with asyncio.timeout(2):  # by the STOP, not by the deadline
                await until(lambda: gate.cancelled and wire.server.running == 0)

    run(test)


@pytest.mark.parametrize(
    ("key", "timeout", "outcome"),
    [
        ("none", 5, Outcome.UNROUTABLE),
        ("refuse", 5, Outcome.BUSY),
        ("wait", 0.05, Outcome.EXPIRED),
    ],
)
def test_a_stream_without_replies_has_its_outcome(
    key: str, timeout: float, outcome: Outcome
) -> None:
    async def refuse(_: Request) -> None:
        raise Busy

    async def wait(_: Request) -> None:
        await asyncio.sleep(5)

    async def test() -> None:
        async with (
            wired({"refuse": refuse, "wait": wait}) as wire,
            wire.client.stream(key, timeout=timeout) as replies,
        ):
            assert [reply async for reply in replies] == []
            assert replies.outcome is outcome

    run(test)


def test_a_stream_without_a_connection_is_unroutable() -> None:
    async def test() -> None:
        async with Server().stream("nobody", "echo", timeout=5) as replies:
            assert [reply async for reply in replies] == []
            assert replies.outcome is Outcome.UNROUTABLE
        async with Peer().stream("echo", timeout=5) as replies:
            assert replies.outcome is Outcome.UNROUTABLE

    run(test)


def test_closing_the_peer_ends_the_loop_with_peer_closed() -> None:
    async def test() -> None:
        gate = Gate()
        async with wired({"gate": gate}) as wire:
            async with wire.client.stream("gate", timeout=5) as replies:
                await anext(replies)
                closing = asyncio.create_task(wire.client.aclose())
                with pytest.raises(PeerClosed):
                    await anext(replies)
                await closing
            with pytest.raises(PeerClosed):
                async with wire.client.stream("gate", timeout=5):
                    pass

    run(test)


def test_a_reconnect_gives_each_reply_once() -> None:
    async def test() -> None:
        gate = Gate()
        async with wired({"gate": gate}) as wire:
            async with wire.client.stream("gate", timeout=5) as replies:
                got = [(await anext(replies)).body]
                await wire.disconnect()
                await wire.connect()
                gate.open.set()
                got += [reply.body async for reply in replies]
            assert got == [b"first", b"last"]
            assert replies.outcome is Outcome.COMPLETED
            assert gate.started == [b""]

    run(test)


def test_a_server_streams_from_a_party() -> None:
    async def test() -> None:
        server = Server()
        client = Peer(handlers={"numbers": numbers})
        near, far = memory_pair()
        tasks = [
            asyncio.create_task(client.serve(near)),
            asyncio.create_task(server.serve("a", far)),
        ]
        try:
            await until(lambda: server.connected == ("a",))
            async with server.stream("a", "numbers", b"3", timeout=5) as replies:
                assert [number(reply.body) async for reply in replies] == [0, 1, 2]
        finally:
            await client.aclose()
            await server.aclose()
            await asyncio.gather(*tasks, return_exceptions=True)

    run(test)


def test_a_stall_does_not_close_a_checked_connection() -> None:
    async def test() -> None:
        # The stall time is cut to half of silence, so the PINGs are heard again in time.
        checked = Config(ping=0.05, silence=0.4, stream_queue=2, stream_stall=60)
        async with wired(
            {"numbers": numbers, "echo": echo}, client=checked, server=checked
        ) as wire:
            async with wire.client.stream("numbers", b"100", timeout=5) as replies:
                await anext(replies)
                await asyncio.sleep(0.6)
                with pytest.raises(StreamStalled):
                    await anext(replies)
            assert wire.client.connected
            assert (await wire.client.request("echo", b"y", timeout=5)).one() == b"y"

    run(test)


@pytest.mark.parametrize("config", [Config(stream_queue=0), Config(stream_stall=0)])
def test_stream_settings_out_of_range(config: Config) -> None:
    with pytest.raises(ValueError, match="stream"):
        Peer(config=config)
