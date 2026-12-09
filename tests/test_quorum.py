"""``request_quorum`` over real ``Peer`` objects: outcomes, STOP, repeats, cancel, reconnect."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator

import pytest

from rulfo import Body, Busy, Handler, Known, Outcome, Peer, QuorumOutcome, Request, request_quorum
from rulfo._peer import Party
from rulfo._types import Config
from test_peer_asyncio import Wire, echo, run, until


class Slow:
    """A handler that waits to be let through, and says when it started and was cancelled."""

    def __init__(self) -> None:
        self.open = asyncio.Event()
        self.started = 0
        self.cancelled = False

    async def __call__(self, request: Request) -> bytes:
        self.started += 1
        try:
            await self.open.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return b"late"


async def refuse(request: Request) -> None:
    raise Busy


@contextlib.asynccontextmanager
async def parties(*handlers: Handler) -> AsyncGenerator[list[Wire]]:
    """One connected client and server for each handler."""
    wires = [Wire({"task": handler}, Config(ping=0), Config(ping=0)) for handler in handlers]
    try:
        for wire in wires:
            await wire.connect()
        yield wires
    finally:
        for wire in wires:
            await wire.client.aclose()
            await wire.server.aclose()
            await asyncio.gather(*wire.tasks, return_exceptions=True)


def test_reached_when_enough_completed_and_the_other_gets_a_stop() -> None:
    async def scenario() -> None:
        slow = Slow()
        async with parties(echo, echo, slow) as wires:
            quorum = await request_quorum(
                [w.client for w in wires], "task", b"x", need=2, timeout=5
            )
            assert quorum.outcome is QuorumOutcome.REACHED
            assert quorum.known == (Known.COMPLETED, Known.COMPLETED, Known.UNKNOWN)
            assert quorum.results[2] is None
            await until(lambda: slow.cancelled)

    run(scenario)


def test_unreachable_when_too_many_refused_and_the_other_gets_a_stop() -> None:
    async def scenario() -> None:
        slow = Slow()
        async with parties(refuse, refuse, slow) as wires:
            quorum = await request_quorum([w.client for w in wires], "task", need=2, timeout=5)
            assert quorum.outcome is QuorumOutcome.UNREACHABLE
            assert quorum.known == (Known.REFUSED, Known.REFUSED, Known.UNKNOWN)
            await until(lambda: slow.cancelled)

    run(scenario)


def test_unreachable_can_follow_work() -> None:
    async def scenario() -> None:
        async with parties(echo, refuse, refuse) as wires:
            quorum = await request_quorum([w.client for w in wires], "task", need=2, timeout=5)
            assert quorum.outcome is QuorumOutcome.UNREACHABLE
            assert quorum.known == (Known.COMPLETED, Known.REFUSED, Known.REFUSED)

    run(scenario)


def test_unroutable_counts_as_refused() -> None:
    async def scenario() -> None:
        async with parties(echo, echo) as wires:
            quorum = await request_quorum(
                [wires[0].client, wires[1].client], "none", need=1, timeout=5
            )
            assert quorum.outcome is QuorumOutcome.UNREACHABLE
            assert quorum.known == (Known.REFUSED, Known.REFUSED)

    run(scenario)


def test_expired_at_the_deadline_and_every_party_is_unknown() -> None:
    async def scenario() -> None:
        first, second = Slow(), Slow()
        async with parties(first, second) as wires:
            quorum = await request_quorum([w.client for w in wires], "task", need=1, timeout=0.05)
            assert quorum.outcome is QuorumOutcome.EXPIRED
            assert quorum.known == (Known.UNKNOWN, Known.UNKNOWN)

    run(scenario)


def test_the_outcome_does_not_change_when_a_late_answer_arrives() -> None:
    async def scenario() -> None:
        slow = Slow()
        async with parties(echo, slow) as wires:
            quorum = await request_quorum([w.client for w in wires], "task", need=1, timeout=5)
            assert quorum.outcome is QuorumOutcome.REACHED
            slow.open.set()
            await asyncio.sleep(0.05)
            assert quorum.known == (Known.COMPLETED, Known.UNKNOWN)

    run(scenario)


def test_one_party_twice_is_refused_before_anything_is_sent() -> None:
    async def scenario() -> None:
        slow = Slow()
        async with parties(slow, echo) as wires:
            client = wires[0].client
            with pytest.raises(ValueError, match="twice"):
                await request_quorum([client, wires[1].client, client], "task", need=2, timeout=5)
            await asyncio.sleep(0.02)
            assert slow.started == 0

    run(scenario)


def test_names_of_one_party_are_one_party() -> None:
    async def scenario() -> None:
        party = Party(Config(ping=0))
        first = Peer(config=Config(ping=0), _party=party)
        second = Peer(config=Config(ping=0), _party=party)
        with pytest.raises(ValueError, match="twice"):
            await request_quorum([first, second], "task", need=1, timeout=5)

    run(scenario)


@pytest.mark.parametrize("need", [0, 4, -1])
def test_need_outside_the_parties_is_refused(need: int) -> None:
    async def scenario() -> None:
        async with parties(echo, echo, echo) as wires:
            with pytest.raises(ValueError, match="need"):
                await request_quorum([w.client for w in wires], "task", need=need, timeout=5)

    run(scenario)


def test_a_body_is_refused() -> None:
    async def scenario() -> None:
        async with parties(echo) as wires:
            with pytest.raises(TypeError, match="Body"):
                await request_quorum([wires[0].client], "task", Body.of(b"x"), need=1, timeout=5)  # type: ignore[arg-type]

    run(scenario)


def test_cancelling_the_call_stops_every_party() -> None:
    async def scenario() -> None:
        first, second = Slow(), Slow()
        async with parties(first, second) as wires:
            call = asyncio.create_task(
                request_quorum([w.client for w in wires], "task", need=2, timeout=5)
            )
            await until(lambda: first.started == 1 and second.started == 1)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            await until(lambda: first.cancelled and second.cancelled)

    run(scenario)


def test_a_request_stays_open_across_a_reconnect() -> None:
    async def scenario() -> None:
        slow = Slow()
        async with parties(slow, echo) as wires:
            call = asyncio.create_task(
                request_quorum([w.client for w in wires], "task", need=2, timeout=5)
            )
            await until(lambda: slow.started == 1)
            await wires[0].disconnect()
            await wires[0].connect()
            slow.open.set()
            quorum = await call
            assert quorum.outcome is QuorumOutcome.REACHED
            assert quorum.known == (Known.COMPLETED, Known.COMPLETED)
            assert quorum.results[0] is not None
            assert quorum.results[0].outcome is Outcome.COMPLETED
            assert slow.started == 1

    run(scenario)
