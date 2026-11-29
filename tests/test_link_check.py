"""The link check in the Python package: PINGs, and a connection that goes silent.

``test_link_check_conformance.py`` replays the model on ``PeerState``.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator

import pytest

from links import HEADER, ID, Link, frames
from rulfo import (
    Closed,
    Config,
    Outcome,
    Peer,
    PeerState,
    ProtocolError,
    Request,
    Server,
    Silent,
    Transport,
)
from rulfo.testing import memory_pair
from test_peer_asyncio import Gate, echo, run, until

# In milliseconds: a step of 25, and a limit of 400.
CHECKED = Config(ping=0.1, silence=0.4)
# For asyncio, in real time.
QUICK = Config(ping=0.02, silence=0.1)
PING = 0x05
# What rulfo 0.1.14 sends first: a preface with capability bit 0 only, then its CLOCK.
OLD_PREFACE = bytes.fromhex("52554c4601000100")
OLD_CLOCK = bytes.fromhex("0000000004000000" + "00" * 24)


def kinds(data: bytes) -> list[int]:
    return [frame[4] for frame in frames(data) if not frame.startswith(b"RULF")]


def closed_at(state: PeerState, start: int) -> int | None:
    """Calls ``poll`` when ``state`` asks for it, and returns when it closed as silent."""
    now = start
    while now < start + 5000:
        due = state.next_time()
        assert due is not None
        now = max(due, now + 1)
        if state.poll(now) == [Closed("RF_ERR_SILENT")]:
            return now
    return None


# --- PeerState ---------------------------------------------------------------


def test_silence_is_noticed_without_a_request() -> None:
    link = Link.with_config(CHECKED)
    link.connect()
    at = closed_at(link.requester, 0)
    assert at is not None
    assert 400 < at <= 450  # the limit, and at most one step more


def test_bytes_passed_again_do_not_count_as_heard() -> None:
    link = Link.with_config(CHECKED)
    link.connect()
    link.requester.request(ID, "op", b"", 100_000, 0)
    link.replier.receive(link.requester.data_to_send(), 0)
    link.replier.reply(ID, b"a reply that stops in the middle")
    assert link.requester.receive(link.replier.data_to_send()[: HEADER + 5], 0) == []
    for now in range(25, 2000, 25):
        if link.requester.receive(b"", now) == [Closed("RF_ERR_SILENT")]:
            assert 400 < now <= 450
            return
    pytest.fail("the silent connection was not closed")


def test_an_idle_peer_sleeps_for_a_step_and_one_with_a_request_for_a_second() -> None:
    async def test() -> None:
        gate = Gate()
        server = Peer(handlers={"gate": gate})
        client = Peer()  # a ping time of 10 s and a silence time of 30 s: a step of 2.5 s
        near, far = memory_pair()
        tasks = [asyncio.create_task(client.serve(near)), asyncio.create_task(server.serve(far))]
        await client.wait_connected()

        def wait() -> float:
            timer = client._timer  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            assert timer is not None
            return timer.when() - asyncio.get_running_loop().time()

        await asyncio.sleep(0.05)
        assert 2 < wait() <= 2.5
        asking = asyncio.create_task(client.request("gate", timeout=60))
        await until(lambda: len(gate.started) == 1)
        assert wait() <= 1
        gate.open.set()
        await asking
        await asyncio.sleep(1.05)  # the timer of the request fires once more
        assert wait() > 1
        await client.aclose()
        await server.aclose()
        await asyncio.gather(*tasks, return_exceptions=True)

    run(test)


def test_a_long_pause_adds_one_step() -> None:
    link = Link.with_config(CHECKED)
    link.connect()
    assert link.requester.poll(1_000_000) == []
    assert closed_at(link.requester, 1_000_000) is not None


def test_a_side_that_takes_nothing_gets_one_ping_each_ping_time() -> None:
    link = Link.with_config(CHECKED)
    link.connect()
    for now in range(25, 401, 25):  # nobody takes the bytes in between
        assert link.requester.poll(now) == []
    assert kinds(link.requester.data_to_send()) == [PING] * 4


def test_an_old_peer_gets_no_ping_and_is_never_silent() -> None:
    state = PeerState(CHECKED)
    state.connected(0)
    state.receive(OLD_PREFACE + OLD_CLOCK, 0)
    assert state.ready
    assert not state.checked
    for now in range(25, 5000, 25):
        assert state.poll(now) == []
    assert PING not in kinds(state.data_to_send())


@pytest.mark.parametrize(("mine", "theirs"), [(0, 0.1), (0.1, 0), (0, 0)])
def test_both_sides_must_have_the_check_on(mine: float, theirs: float) -> None:
    link = Link(PeerState(Config(ping=mine)), PeerState(Config(ping=theirs)))
    link.connect()
    assert not link.requester.checked
    assert not link.replier.checked
    for now in range(25, 2000, 25):
        assert link.requester.poll(now) == []
        assert link.replier.poll(now) == []
        link.pump()


def test_checked_is_false_without_a_connection() -> None:
    link = Link.with_config(CHECKED)
    assert not link.requester.checked
    link.connect()
    assert link.requester.checked
    link.disconnect()
    assert not link.requester.checked


@pytest.mark.parametrize("ping", [0, 0.1])
def test_the_preface_offers_the_check_when_it_is_on(ping: float) -> None:
    state = PeerState(Config(ping=ping))
    state.connected(0)
    assert state.data_to_send()[6] == (0b1011 if ping else 0b1001)


@pytest.mark.parametrize(
    "config",
    [
        Config(ping=-1),
        Config(ping=0.0001),
        Config(silence=0),
        Config(silence=-1),
        Config(ping=0, silence=-1),
        Config(ping=1e10),
    ],
)
def test_link_check_settings_out_of_range(config: Config) -> None:
    with pytest.raises(ValueError, match=r"ping|silence|range"):
        PeerState(config)


# --- Peer and Server ---------------------------------------------------------


class Mutable:
    """A transport that can stop delivering without closing.

    ``muted`` stops both directions of this end, ``loses`` only what this end sends.
    """

    def __init__(self, inner: Transport) -> None:
        self.inner = inner
        self.muted = False
        self.loses = False

    async def send(self, data: bytes) -> None:
        if not (self.muted or self.loses):
            await self.inner.send(data)

    async def recv(self) -> bytes:
        while True:
            data = await self.inner.recv()
            if not data or not self.muted:
                return data

    async def close(self) -> None:
        await self.inner.close()


@contextlib.asynccontextmanager
async def closing(*peers: Peer | Server) -> AsyncGenerator[None]:
    try:
        yield
    finally:
        for peer in peers:
            await peer.aclose()


def test_idle_peers_stay_connected() -> None:
    async def test() -> None:
        left, right = Peer(config=QUICK), Peer(handlers={"echo": echo}, config=QUICK)
        near, far = memory_pair()
        async with closing(left, right):
            tasks = [asyncio.create_task(left.serve(near)), asyncio.create_task(right.serve(far))]
            await until(lambda: left.checked and right.checked)
            await asyncio.sleep(0.5)  # 5 times the silence limit
            assert not any(task.done() for task in tasks)
            assert (await left.request("echo", b"x", timeout=5)).one() == b"x"
        await asyncio.gather(*tasks)

    run(test)


def test_a_blocked_event_loop_does_not_report_silence() -> None:
    async def test() -> None:
        left, right = Peer(config=QUICK), Peer(config=QUICK)
        near, far = memory_pair()
        async with closing(left, right):
            tasks = [asyncio.create_task(left.serve(near)), asyncio.create_task(right.serve(far))]
            await until(lambda: left.checked and right.checked)
            time.sleep(0.4)  # noqa: ASYNC251 -- the pause this test is about
            await asyncio.sleep(0.2)
            assert not any(task.done() for task in tasks)
        await asyncio.gather(*tasks)

    run(test)


def test_a_connection_that_goes_silent_raises_silent_on_both_sides() -> None:
    async def test() -> None:
        left, right = Peer(config=QUICK), Peer(config=QUICK)
        near, far = (Mutable(end) for end in memory_pair())
        async with closing(left, right):
            tasks = [asyncio.create_task(left.serve(near)), asyncio.create_task(right.serve(far))]
            await until(lambda: left.checked and right.checked)
            near.muted = far.muted = True
            ended = await asyncio.gather(*tasks, return_exceptions=True)
            # One side reports it. The other can learn it from the close that follows.
            assert any(isinstance(end, Silent) for end in ended)
            assert all(end is None or isinstance(end, Silent) for end in ended)
            assert not left.connected
            assert not left.checked

    run(test)


def test_a_request_open_at_a_silent_close_runs_once() -> None:
    async def test() -> None:
        gate = Gate()
        client = Peer(config=QUICK)
        worker = Peer(handlers={"gate": gate}, config=QUICK)
        near, far = (Mutable(end) for end in memory_pair())
        async with closing(client, worker):
            first = [
                asyncio.create_task(client.serve(near)),
                asyncio.create_task(worker.serve(far)),
            ]
            await client.wait_connected()
            call = asyncio.create_task(client.request("gate", b"x", timeout=5))
            await until(lambda: len(gate.started) == 1)
            near.muted = far.muted = True
            await asyncio.gather(*first, return_exceptions=True)
            assert not call.done()
            a, b = memory_pair()
            second = [asyncio.create_task(client.serve(a)), asyncio.create_task(worker.serve(b))]
            gate.open.set()
            result = await call
            assert result.outcome is Outcome.COMPLETED
            assert [reply.body for reply in result.replies] == [b"first", b"last"]
            assert gate.started == [b"x"]
        await asyncio.gather(*second)

    run(test)


def test_a_silent_party_leaves_the_server() -> None:
    async def who(request: Request) -> bytes:
        return request.caller.encode()

    async def test() -> None:
        server = Server(handlers={"who": who}, config=QUICK)
        client = Peer(config=QUICK)
        near, far = (Mutable(end) for end in memory_pair())
        async with closing(client, server):
            talking = asyncio.create_task(client.serve(near))
            serving = asyncio.create_task(server.serve("a", far))
            await until(lambda: server.connected == ("a",))
            near.loses = True  # nothing of the client arrives at the server any more
            with pytest.raises(Silent) as silent:
                await serving
            assert isinstance(silent.value, ProtocolError)
            assert silent.value.status == "RF_ERR_SILENT"
            assert server.connected == ()
            result = await server.request("a", "echo", timeout=5)
            assert result.outcome is Outcome.UNROUTABLE
        await asyncio.gather(talking, return_exceptions=True)

    run(test)


def test_requests_do_not_set_a_timer_each() -> None:
    async def test() -> None:
        server = Peer(handlers={"gate": echo})
        client = Peer()
        near, far = memory_pair()
        tasks = [asyncio.create_task(client.serve(near)), asyncio.create_task(server.serve(far))]
        await client.wait_connected()
        timers: dict[Peer, list[object]] = {client: [], server: []}
        for _ in range(100):
            await client.request("gate", timeout=60)
            for peer, seen in timers.items():
                timer = peer._timer  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
                if timer not in seen:
                    seen.append(timer)
        # One for the open requests, set again about once a second, and one idle one.
        assert [len(seen) <= 5 for seen in timers.values()] == [True, True], timers
        await client.aclose()
        await server.aclose()
        await asyncio.gather(*tasks)

    run(test)
