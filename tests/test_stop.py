"""STOP: a requester that stops waiting tells the replier, which cancels the handler."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import Callable

import pytest

from links import ID, Link, frames
from rulfo import (
    Busy,
    CallError,
    Config,
    Ended,
    Outcome,
    Peer,
    PeerState,
    Request,
    RequestReceived,
    Server,
    StopReceived,
    StreamStalled,
    Transport,
)
from rulfo._peer import _boot_clock  # pyright: ignore[reportPrivateUsage]
from rulfo.testing import memory_pair
from test_peer_asyncio import Gate, run, until, wired
from test_server import clock

REQUEST, REPLY, END, STOP = 0x01, 0x02, 0x03, 0x06
STOP_BIT = 0x08
NO_PING = Config(ping=0)


# Far away: a handler that is cancelled in a test was not cancelled by its deadline.
LONG = 60


def kinds(data: bytes) -> list[int]:
    return [frame[4] for frame in frames(data) if not frame.startswith(b"RULF")]


async def soon(condition: Callable[[], bool]) -> None:
    """Waits for ``condition``, for much less than ``LONG``."""
    async with asyncio.timeout(2):
        await until(condition)


# --- PeerState ---------------------------------------------------------------


def test_a_stop_is_one_frame_and_the_replier_is_told_once() -> None:
    link = Link()
    link.connect()
    assert link.requester.accepts_stop
    link.request()
    link.replier.reply(ID, b"one")
    link.pump()
    assert link.replier.stored_bytes > 0

    link.requester.abandon(ID, stop=True)
    assert link.requester.idle
    sent = link.requester.data_to_send()
    assert sent == bytes([0, 0, 0, 0, STOP, 0, 0, 0]) + ID + bytes(8)
    assert link.replier.receive(sent, 0) == [StopReceived(ID)]
    assert link.replier.receive(sent, 0) == []
    # Rule 18: nothing more is sent for the id, and nothing is kept to send again.
    assert link.replier.stored_bytes == 0
    link.replier.reply(ID, b"two")
    assert link.replier.stored_bytes == 0
    link.replier.give_up(ID)
    assert link.replier.data_to_send() == b""
    with pytest.raises(CallError, match="RF_ERR_STATE"):
        link.replier.reply(ID, b"three")
    # A second call does nothing.
    link.requester.abandon(ID, stop=True)
    assert link.requester.data_to_send() == b""


def test_a_stopped_request_can_end_and_its_end_is_not_sent() -> None:
    link = Link()
    link.connect()
    link.request()
    link.requester.abandon(ID, stop=True)
    link.pump()
    assert link.ran[-1] == StopReceived(ID)
    link.replier.end(ID)
    assert link.replier.data_to_send() == b""
    with pytest.raises(CallError, match="RF_ERR_STATE"):
        link.replier.end(ID)


def test_the_id_of_a_stopped_request_is_kept_until_the_keep_time() -> None:
    link = Link.with_config(NO_PING)
    link.connect()
    link.request(deadline=1000)
    link.requester.abandon(ID, stop=True)
    link.pump()
    # Rule 7: not while the handler runs.
    assert link.replier.poll(1000 + 60_000) == []
    assert not link.replier.idle
    link.replier.give_up(ID)
    assert link.replier.next_time() == 1000 + 60_000
    assert link.replier.poll(1000 + 60_000) == []
    assert link.replier.idle


def test_without_stop_nothing_is_sent() -> None:
    link = Link()
    link.connect()
    link.request()
    link.requester.abandon(ID)
    assert link.requester.data_to_send() == b""
    assert link.requester.idle


def without_the_stop_bit(data: bytes) -> bytes:
    """``data`` as rulfo 0.1.26 sends it: a preface without the stop bit."""
    assert data.startswith(b"RULF")
    assert data[6] & STOP_BIT
    return data[:6] + bytes([data[6] & ~STOP_BIT]) + data[7:]


def test_a_peer_of_0_1_26_gets_no_stop_and_nothing_else_that_is_new() -> None:
    link = Link.with_config(NO_PING)
    link.requester.connected(0)
    link.replier.connected(0)
    link.requester.receive(without_the_stop_bit(link.replier.data_to_send()), 0)
    to_old = bytearray(link.requester.data_to_send())
    link.replier.receive(bytes(to_old), 0)
    link.requester.receive(link.replier.data_to_send(), 0)
    assert link.requester.ready
    assert not link.requester.accepts_stop

    link.requester.request(ID, "op", b"ask", 1000, 0)
    to_old += link.requester.data_to_send()
    link.requester.abandon(ID, stop=True)
    assert link.requester.idle
    to_old += link.requester.data_to_send()
    # The preface has one more bit, which an old peer ignores. Every frame is an old one.
    assert kinds(bytes(to_old)) == [0x04, REQUEST]


def test_a_stop_without_a_connection_goes_on_the_next_one() -> None:
    link = Link()
    link.connect()
    link.request()
    link.disconnect()
    link.requester.abandon(ID, stop=True)
    assert link.requester.data_to_send() == b""
    assert not link.requester.idle
    assert link.requester.next_time() == 1000
    link.ran.clear()
    link.connect()
    assert link.ran[1:] == [StopReceived(ID)]  # after Ready: the STOP and no copy
    assert link.requester.idle


def test_a_stop_that_waits_is_dropped_at_the_deadline() -> None:
    link = Link()
    link.connect()
    link.request()
    link.disconnect()
    link.requester.abandon(ID, stop=True)
    assert link.requester.poll(999) == []
    assert not link.requester.idle
    assert link.requester.poll(1000) == []  # no outcome (rule 15)
    assert link.requester.idle


@pytest.mark.parametrize("copy", [False, True], ids=["request", "request_copy"])
def test_a_call_cancelled_without_a_connection_stops_the_handler_later(copy: bool) -> None:  # noqa: FBT001
    async def test() -> None:
        gate = Gate()
        async with wired({"gate": gate}) as wire:
            call = (
                wire.client.request_copy(
                    os.urandom(16),
                    "gate",
                    deadline_ms=_boot_clock() + LONG * 1000,
                    sent_before=False,
                    stop=True,
                )
                if copy
                else wire.client.request("gate", timeout=LONG)
            )
            asking = asyncio.create_task(call)
            await until(lambda: len(gate.started) == 1)
            await wire.disconnect()
            asking.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asking
            await asyncio.sleep(0.02)
            assert not gate.cancelled
            assert not wire.client.idle
            await wire.connect()
            await soon(lambda: gate.cancelled and not wire.server.running)
            await until(lambda: wire.client.idle)

    run(test)


def test_a_server_keeps_the_peer_that_still_has_to_send_a_stop() -> None:
    async def test() -> None:
        gate = Gate()
        server = Server(clock=clock)
        client = Peer(handlers={"gate": gate}, clock=clock)
        tasks: list[asyncio.Task[None]] = []

        async def join(name: str, peer: Peer) -> Transport:
            near, far = memory_pair()
            tasks.append(asyncio.create_task(peer.serve(near)))
            tasks.append(asyncio.create_task(server.serve(name, far)))
            await until(lambda: name in server.connected)
            return near

        near = await join("a", client)
        asking = asyncio.create_task(server.request("a", "gate", timeout=LONG))
        await until(lambda: len(gate.started) == 1)
        await near.close()
        await until(lambda: "a" not in server.connected and not client.connected)
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
        other = Peer(clock=clock)
        await join("b", other)  # a new connection drops the idle peers
        await join("a", client)
        await soon(lambda: gate.cancelled and not client.running)
        await server.aclose()
        for peer in (client, other):
            await peer.aclose()
        await asyncio.gather(*tasks, return_exceptions=True)

    run(test)


def test_a_stop_follows_the_copy_that_was_sent_again() -> None:
    link = Link.with_config(NO_PING)
    link.connect()
    link.request()
    link.replier.reply(ID, b"one")
    link.disconnect()
    link.requester.connected(0)
    link.replier.connected(0)
    sent = bytearray()
    for _ in range(3):
        to_replier = link.requester.data_to_send()
        sent += to_replier
        link.ran += link.replier.receive(to_replier, 0)
        link.got += link.requester.receive(link.replier.data_to_send(), 0)
    link.requester.abandon(ID, stop=True)
    to_replier = link.requester.data_to_send()
    sent += to_replier
    assert kinds(bytes(sent)) == [0x04, REQUEST, STOP]
    assert frames(bytes(sent))[2][5] == 1  # marked as sent again
    assert link.replier.receive(to_replier, 0) == [StopReceived(ID)]


def test_a_stop_for_a_request_that_was_refused_or_has_ended_gives_no_event() -> None:
    link = Link()
    link.connect()
    link.request()
    link.replier.refuse(ID)
    link.requester.abandon(ID, stop=True)
    link.ran.clear()
    link.pump()
    assert link.ran == []
    assert link.replier.idle

    other = bytes(16)
    link.request(other)
    link.replier.end(other)
    link.requester.abandon(other, stop=True)
    link.ran.clear()
    link.pump()
    assert link.ran == []


def test_a_copy_after_the_stop_does_not_run_and_gets_nothing() -> None:
    """What a program that breaks rule 17 gets: the other process waits until ``expired``."""
    link = Link.with_config(NO_PING)
    link.connect()
    link.request(deadline=1000)
    link.replier.reply(ID, b"one")
    link.requester.abandon(ID, stop=True)
    link.pump()
    link.replier.give_up(ID)
    link.disconnect()

    link.requester = PeerState(NO_PING)  # another process, with the same id
    link.got.clear()
    link.ran.clear()
    link.connect()
    link.requester.request(ID, "op", b"ask", 1000, 0, sent_before=True)
    link.pump()
    assert not any(isinstance(event, RequestReceived) for event in link.ran)
    assert link.got[1:] == []
    assert link.requester.poll(1000) == [Ended(ID, Outcome.EXPIRED, 0)]


def test_a_refusal_after_the_stop_keeps_the_id() -> None:
    link = Link.with_config(NO_PING)
    link.connect()
    link.request(deadline=1000)
    link.requester.abandon(ID, stop=True)
    link.pump()
    link.replier.refuse(ID)
    assert link.replier.data_to_send() == b""
    assert not link.replier.idle
    link.disconnect()

    link.requester = PeerState(NO_PING)  # another process, with the same id
    link.ran.clear()
    link.connect()
    link.requester.request(ID, "op", b"ask", 1000, 0, sent_before=True)
    link.pump()
    assert not any(isinstance(event, RequestReceived) for event in link.ran)
    link.replier.poll(1000 + 60_000)
    assert link.replier.idle


def test_a_handler_that_says_busy_after_the_stop_does_not_run_again() -> None:
    async def busy(request: Request) -> None:
        try:
            await asyncio.sleep(LONG)
        except asyncio.CancelledError:
            raise Busy from None

    async def test() -> None:
        async with wired({"busy": busy}) as wire:
            asking = asyncio.create_task(wire.client.request("busy", timeout=LONG))
            await soon(lambda: wire.server.running == 1)
            asking.cancel()
            await asyncio.gather(asking, return_exceptions=True)
            await soon(lambda: not wire.server.running)
            assert not wire.server.idle  # the id is kept (rule 18)

    run(test)


# --- Peer --------------------------------------------------------------------


def test_cancelling_a_request_cancels_its_handler() -> None:
    async def test() -> None:
        gate = Gate()
        async with wired({"gate": gate}) as wire:
            asking = asyncio.create_task(wire.client.request("gate", timeout=LONG))
            await until(lambda: len(gate.started) == 1)
            asking.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asking
            await soon(lambda: gate.cancelled and not wire.server.running)
            assert not wire.server._handling  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            assert wire.client.idle
            assert not wire.server.idle  # the id is kept (rule 7)

    run(test)


def test_a_stream_that_stalls_cancels_its_handler() -> None:
    cancelled = asyncio.Event()

    async def flood(request: Request) -> None:
        try:
            while True:
                await request.reply(bytes(1000))
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def test() -> None:
        config = Config(stream_queue=2, stream_stall=0.05)
        async with wired({"flood": flood}, client=config) as wire:
            async with wire.client.stream("flood", timeout=LONG) as replies:
                await anext(replies)
                # The stall cancels the handler. A fixed sleep was too short on a loaded machine.
                await soon(cancelled.is_set)
                with pytest.raises(StreamStalled):
                    await anext(replies)
            await soon(lambda: not wire.server.running)

    run(test)


class Recorded:
    """A transport that keeps what it was asked to send."""

    def __init__(self, inner: Transport) -> None:
        self.inner = inner
        self.sent = bytearray()

    async def send(self, data: bytes) -> None:
        self.sent += data
        await self.inner.send(data)

    async def recv(self) -> bytes:
        return await self.inner.recv()

    async def close(self) -> None:
        await self.inner.close()


def test_a_handler_that_ignores_the_cancellation_sends_nothing_more() -> None:
    swallowed = asyncio.Event()
    go_on = asyncio.Event()

    async def stubborn(request: Request) -> bytes:
        await request.reply(b"first")
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(LONG)
        swallowed.set()
        await go_on.wait()
        await request.reply(b"late")
        return b"last"

    async def test() -> None:
        client, server = Peer(config=NO_PING), Peer(handlers={"op": stubborn}, config=NO_PING)
        near, far = memory_pair()
        recorded = Recorded(far)
        tasks = [
            asyncio.create_task(client.serve(near)),
            asyncio.create_task(server.serve(recorded)),
        ]
        await client.wait_connected()
        try:
            async with client.stream("op", timeout=LONG) as replies:
                assert (await anext(replies)).body == b"first"
            await soon(swallowed.is_set)
            assert server.running == 1  # it keeps its place while it runs
            before = kinds(bytes(recorded.sent))
            assert before == [0x04, REPLY]
            go_on.set()
            await until(lambda: not server.running)
            await asyncio.sleep(0.01)
            assert kinds(bytes(recorded.sent)) == before
        finally:
            go_on.set()  # or a handler that was not cancelled waits for ever
            await client.aclose()
            await server.aclose()
            await asyncio.gather(*tasks, return_exceptions=True)

    run(test)


def test_a_handler_that_goes_on_replying_does_not_hold_the_event_loop() -> None:
    turns = 0
    replies = 500
    done = asyncio.Event()

    async def stubborn(request: Request) -> None:
        await request.reply(b"first")
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(LONG)
        before = turns
        for _ in range(replies):
            await request.reply(b"late")
        assert turns - before >= replies  # each dropped reply gave the loop a turn
        done.set()

    async def count() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    async def test() -> None:
        async with wired({"op": stubborn}) as wire:
            counting = asyncio.create_task(count())
            async with wire.client.stream("op", timeout=LONG) as stream:
                assert (await anext(stream)).body == b"first"
            await soon(done.is_set)
            counting.cancel()
            await soon(lambda: not wire.server.running)

    run(test)


def test_a_stop_in_the_same_read_as_its_request_ends_the_request() -> None:
    started: list[bytes] = []

    async def never(request: Request) -> None:
        started.append(request.body)

    async def test() -> None:
        now = time.monotonic_ns() // 1_000_000
        server = Peer(handlers={"op": never}, config=NO_PING, clock=lambda: now)
        near, far = memory_pair()
        task = asyncio.create_task(server.serve(far))
        client = PeerState(NO_PING)
        client.connected(now)
        while not client.ready:
            await near.send(client.data_to_send())
            client.receive(await near.recv(), now)
        client.request(ID, "op", b"ask", now + 5000, now)  # the clock of the server stands still
        client.abandon(ID, stop=True)
        both = client.data_to_send()
        assert kinds(both) == [0x04, REQUEST, STOP]  # after the CLOCK of the client
        await near.send(both)
        await until(lambda: not server.idle)
        await until(lambda: not server.running)
        assert started == []
        # The request has ended: its id is forgotten after the keep time. Without the end the
        # id would stay for ever.
        state = server._state  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
        assert state.next_time() == now + 5000 + 60_000
        assert state.poll(now + 5000 + 60_000) == []
        assert server.idle
        await server.aclose()
        await task

    run(test)


@pytest.mark.parametrize("sent_before", [False, True])
def test_a_cancelled_copy_with_stop_cancels_its_handler(sent_before: bool) -> None:  # noqa: FBT001
    async def test() -> None:
        gate = Gate()
        async with wired({"gate": gate}) as wire:
            asking = asyncio.create_task(
                wire.client.request_copy(
                    os.urandom(16),
                    "gate",
                    deadline_ms=_boot_clock() + LONG * 1000,
                    sent_before=sent_before,
                    stop=True,
                )
            )
            await until(lambda: len(gate.started) == 1)
            asking.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asking
            await soon(lambda: gate.cancelled and not wire.server.running)

    run(test)


def test_a_cancelled_copy_does_not_stop_the_request_that_another_process_takes_over() -> None:
    """Rule 17: ``request_copy`` sends no STOP, so the second process gets its outcome."""

    async def test() -> None:
        gate = Gate()
        # One clock for the three: the test sets the deadline on it.
        worker = Peer(handlers={"gate": gate}, clock=clock)
        first, second = Peer(clock=clock), Peer(clock=clock)
        request_id = os.urandom(16)
        deadline = clock() + 5000
        tasks: list[asyncio.Task[None]] = []

        async def join(requester: Peer) -> None:
            near, far = memory_pair()
            tasks.append(asyncio.create_task(requester.serve(near)))
            tasks.append(asyncio.create_task(worker.serve(far)))
            await requester.wait_connected()

        await join(first)
        lost = asyncio.create_task(
            first.request_copy(request_id, "gate", b"x", deadline_ms=deadline, sent_before=False)
        )
        await until(lambda: len(gate.started) == 1)
        lost.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lost
        await asyncio.sleep(0.02)  # a STOP would arrive now
        assert not gate.cancelled

        await join(second)
        call = asyncio.create_task(
            second.request_copy(request_id, "gate", b"x", deadline_ms=deadline, sent_before=True)
        )
        await asyncio.sleep(0.02)
        gate.open.set()
        result = await call
        assert result.outcome is Outcome.COMPLETED
        assert [r.body for r in result.replies] == [b"first", b"last"]
        assert gate.started == [b"x"]
        for peer in (first, second, worker):
            await peer.aclose()
        await asyncio.gather(*tasks, return_exceptions=True)

    run(test)


def test_closing_a_peer_sends_no_stop() -> None:
    async def test() -> None:
        gate = Gate()
        async with wired({"gate": gate}) as wire:
            asking = asyncio.create_task(wire.client.request("gate", timeout=5))
            await until(lambda: len(gate.started) == 1)
            await wire.client.aclose()
            await asyncio.gather(asking, return_exceptions=True)
            await asyncio.sleep(0.02)
            assert not gate.cancelled
            gate.open.set()
            await until(lambda: not wire.server.running)

    run(test)


@pytest.mark.parametrize("copy", [False, True], ids=["request", "request_copy"])
def test_a_server_stops_the_handler_of_a_client(copy: bool) -> None:  # noqa: FBT001
    async def test() -> None:
        gate = Gate()
        server = Server(clock=clock)
        client = Peer(handlers={"gate": gate}, clock=clock)
        near, far = memory_pair()
        tasks = [
            asyncio.create_task(client.serve(near)),
            asyncio.create_task(server.serve("a", far)),
        ]
        await until(lambda: "a" in server.connected)
        call = (
            server.request_copy(
                "a",
                os.urandom(16),
                "gate",
                deadline_ms=clock() + LONG * 1000,
                sent_before=False,
                stop=True,
            )
            if copy
            else server.request("a", "gate", timeout=LONG)
        )
        asking = asyncio.create_task(call)
        await until(lambda: len(gate.started) == 1)
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
        await soon(lambda: gate.cancelled and not client.running)
        await server.aclose()
        await client.aclose()
        await asyncio.gather(*tasks, return_exceptions=True)

    run(test)
