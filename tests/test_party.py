"""Names that are one party share the ids it sent: ``Server(party_of=...)``."""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncGenerator, Callable

import pytest

from rulfo import Busy, Config, Outcome, Peer, Request, Result, Server, Transport
from rulfo.testing import memory_pair
from test_peer_asyncio import Gate, run, until
from test_server import clock, kept

# Far away: nothing in these tests ends by its deadline.
LONG_MS = 60_000


def process(name: str) -> str:
    """``api-2`` is a process of the party ``api``."""
    return name.rsplit("-", 1)[0]


class Replicas:
    """A ``Server`` and the client processes that connected to it."""

    def __init__(self, server: Server) -> None:
        self.server = server
        self.clients: dict[str, Peer] = {}
        self.ends: dict[str, Transport] = {}
        self.tasks: list[asyncio.Task[None]] = []

    async def join(self, name: str) -> Peer:
        client = self.clients.get(name) or Peer(clock=clock, config=self.server.config)
        self.clients[name] = client
        near, far = memory_pair()
        self.ends[name] = near
        self.tasks.append(asyncio.create_task(client.serve(near)))
        self.tasks.append(asyncio.create_task(self.server.serve(name, far)))
        await until(lambda: name in self.server.connected and client.connected)
        return client

    async def cut(self, name: str) -> None:
        await self.ends[name].close()
        await until(lambda: name not in self.server.connected and not self.clients[name].connected)


@contextlib.asynccontextmanager
async def replicas(server: Server) -> AsyncGenerator[Replicas]:
    made = Replicas(server)
    try:
        yield made
    finally:
        for client in made.clients.values():
            await client.aclose()
        await server.aclose()
        await asyncio.gather(*made.tasks, return_exceptions=True)


def copy(
    client: Peer, request_id: bytes, deadline: int, *, again: bool, stop: bool = False
) -> asyncio.Task[Result]:
    return asyncio.create_task(
        client.request_copy(
            request_id, "gate", b"x", deadline_ms=deadline, sent_before=again, stop=stop
        )
    )


def bodies(result: Result) -> list[bytes]:
    return [reply.body for reply in result.replies]


@pytest.mark.parametrize("first_stays", [False, True], ids=["first-gone", "first-connected"])
def test_a_second_process_takes_a_running_request_over(first_stays: bool) -> None:  # noqa: FBT001
    async def test() -> None:
        gate = Gate()
        server = Server(handlers={"gate": gate}, clock=clock, party_of=process)
        async with replicas(server) as net:
            first, second = await net.join("api-1"), await net.join("api-2")
            request_id, deadline = os.urandom(16), clock() + LONG_MS
            lost = copy(first, request_id, deadline, again=False)
            await until(lambda: len(gate.started) == 1)
            if not first_stays:
                await net.cut("api-1")
            taken = copy(second, request_id, deadline, again=True)
            await asyncio.sleep(0.02)
            gate.open.set()
            result = await taken
            # The reply from before the takeover is sent again, the later one only once.
            assert result.outcome is Outcome.COMPLETED
            assert bodies(result) == [b"first", b"last"]
            assert gate.started == [b"x"]
            lost.cancel()
            await asyncio.gather(lost, return_exceptions=True)

    run(test)


def test_a_finished_request_is_answered_again_to_a_second_process() -> None:
    async def test() -> None:
        gate = Gate()
        gate.open.set()
        server = Server(handlers={"gate": gate}, clock=clock, party_of=process)
        async with replicas(server) as net:
            first, second = await net.join("api-1"), await net.join("api-2")
            request_id, deadline = os.urandom(16), clock() + LONG_MS
            done = await copy(first, request_id, deadline, again=False)
            again = await copy(second, request_id, deadline, again=True)
            assert done == again
            assert gate.started == [b"x"]

    run(test)


@pytest.mark.parametrize("party_of", [None, process], ids=["no-parties", "another-party"])
def test_names_of_different_parties_share_nothing(
    party_of: Callable[[str], str] | None,
) -> None:
    async def test() -> None:
        gate = Gate()
        gate.open.set()
        server = Server(handlers={"gate": gate}, clock=clock, party_of=party_of)
        async with replicas(server) as net:
            first, other = await net.join("api-1"), await net.join("web-1")
            request_id, deadline = os.urandom(16), clock() + LONG_MS
            await copy(first, request_id, deadline, again=False)
            await copy(other, request_id, deadline, again=True)
            assert gate.started == [b"x", b"x"]

    run(test)


def test_a_second_process_can_stop_a_request_that_it_took_over() -> None:
    async def test() -> None:
        gate = Gate()
        server = Server(handlers={"gate": gate}, clock=clock, party_of=process)
        async with replicas(server) as net:
            first, second = await net.join("api-1"), await net.join("api-2")
            request_id, deadline = os.urandom(16), clock() + LONG_MS
            lost = copy(first, request_id, deadline, again=False)
            await until(lambda: len(gate.started) == 1)
            await net.cut("api-1")
            taken = copy(second, request_id, deadline, again=True, stop=True)
            await asyncio.sleep(0.02)
            taken.cancel()
            await until(lambda: gate.cancelled)
            await asyncio.gather(taken, return_exceptions=True)
            lost.cancel()
            await asyncio.gather(lost, return_exceptions=True)

    run(test)


def test_an_error_after_a_takeover_reaches_the_second_process() -> None:
    async def test() -> None:
        fail = asyncio.Event()
        ran: list[bytes] = []

        async def handler(request: Request) -> None:
            ran.append(request.body)
            await fail.wait()
            raise ValueError("no luck")

        server = Server(handlers={"gate": handler}, clock=clock, party_of=process)
        async with replicas(server) as net:
            first, second = await net.join("api-1"), await net.join("api-2")
            request_id, deadline = os.urandom(16), clock() + LONG_MS
            lost = copy(first, request_id, deadline, again=False)
            await until(lambda: len(ran) == 1)
            taken = copy(second, request_id, deadline, again=True)
            await asyncio.sleep(0.02)
            fail.set()
            result = await taken
            assert result.outcome is Outcome.COMPLETED
            assert bodies(result) == [b"ValueError: no luck"]
            assert result.replies[0].error
            lost.cancel()
            await asyncio.gather(lost, return_exceptions=True)

    run(test)


def test_busy_after_a_takeover_forgets_the_id_and_refuses_nobody() -> None:
    """The second process sent a copy that is marked, so it gets no refusal (rule 11)."""

    async def test() -> None:
        refuse = asyncio.Event()
        ran: list[bytes] = []

        async def handler(request: Request) -> None:
            ran.append(request.body)
            await refuse.wait()
            raise Busy

        server = Server(handlers={"gate": handler}, clock=clock, party_of=process)
        async with replicas(server) as net:
            first, second = await net.join("api-1"), await net.join("api-2")
            request_id, deadline = os.urandom(16), clock() + 500
            lost = copy(first, request_id, deadline, again=False)
            await until(lambda: len(ran) == 1)
            taken = copy(second, request_id, deadline, again=True)
            await asyncio.sleep(0.02)
            refuse.set()
            assert (await taken).outcome is Outcome.EXPIRED
            assert (await lost).outcome is Outcome.EXPIRED

    run(test)


def shared(server: Server) -> int:
    """Parties for which ``server`` keeps a store."""
    return len(server._shared)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


SHORT = Config(handshake=0.1, keep=0.1)


def test_a_name_is_dropped_when_it_answers_no_kept_id() -> None:
    async def test() -> None:
        gate = Gate()
        gate.open.set()
        server = Server(handlers={"gate": gate}, config=SHORT, clock=clock, party_of=process)
        async with replicas(server) as net:
            first = await net.join("api-1")
            await net.join("api-2")
            request_id, deadline = os.urandom(16), clock() + 300
            await copy(first, request_id, deadline, again=False)
            await net.cut("api-1")
            await net.cut("api-2")
            await net.join("web-1")  # a new connection drops the idle peers
            assert kept(server, "api-1")  # it got the copy of the kept id
            assert not kept(server, "api-2")  # another name of the party keeps nothing
            await asyncio.sleep(0.6)
            await net.join("web-2")
            assert not kept(server, "api-1")
            assert shared(server) == 1  # of "web"

    run(test)


def test_the_id_stays_when_the_name_that_sent_it_is_dropped() -> None:
    async def test() -> None:
        gate = Gate()
        gate.open.set()
        server = Server(handlers={"gate": gate}, clock=clock, party_of=process)
        async with replicas(server) as net:
            first, second = await net.join("api-1"), await net.join("api-2")
            request_id, deadline = os.urandom(16), clock() + LONG_MS
            done = await copy(first, request_id, deadline, again=False)
            assert await copy(second, request_id, deadline, again=True) == done
            await net.cut("api-1")
            await net.join("web-1")
            assert not kept(server, "api-1")  # the second one answers the id now
            third = await net.join("api-3")
            assert await copy(third, request_id, deadline, again=True) == done
            assert gate.started == [b"x"]

    run(test)


def test_an_id_given_up_after_a_takeover_is_forgotten_by_the_name_that_answers() -> None:
    """The handler ends on the Peer of the first name, which is then dropped.

    It sends no reply: a stored one would wake the other Peer at the deadline anyway.
    """

    async def test() -> None:
        started: list[bytes] = []
        gone = asyncio.Event()

        async def silent(request: Request) -> None:
            started.append(request.body)
            try:
                await asyncio.Event().wait()
            finally:
                gone.set()

        server = Server(handlers={"gate": silent}, config=SHORT, clock=clock, party_of=process)
        async with replicas(server) as net:
            first, second = await net.join("api-1"), await net.join("api-2")
            request_id, deadline = os.urandom(16), clock() + 300
            lost = copy(first, request_id, deadline, again=False)
            await until(lambda: len(started) == 1)
            taken = copy(second, request_id, deadline, again=True)
            await asyncio.sleep(0.02)
            await net.cut("api-1")
            await net.cut("api-2")
            await asyncio.gather(lost, taken)
            await gone.wait()
            await asyncio.sleep(0)
            # The name that answers the id wakes to forget it, also without a connection.
            answers = server._parties["api-2"].peer  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            assert answers._timer is not None  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            await asyncio.sleep(0.4)
            await net.join("web-1")
            assert not kept(server, "api-1")
            assert not kept(server, "api-2")
            assert shared(server) == 1

    run(test)


def test_a_request_to_a_name_before_it_connects_uses_the_store_of_its_party() -> None:
    async def test() -> None:
        gate = Gate()
        gate.open.set()
        server = Server(handlers={"gate": gate}, clock=clock, party_of=process)
        async with replicas(server) as net:
            early = asyncio.create_task(
                server.request_copy(
                    "api-1", os.urandom(16), "none", deadline_ms=clock() + 5000, sent_before=True
                )
            )
            await asyncio.sleep(0)
            first, second = await net.join("api-1"), await net.join("api-2")
            request_id, deadline = os.urandom(16), clock() + LONG_MS
            await copy(first, request_id, deadline, again=False)
            await copy(second, request_id, deadline, again=True)
            assert gate.started == [b"x"]
            early.cancel()
            await asyncio.gather(early, return_exceptions=True)

    run(test)


def test_a_party_of_a_name_that_fails_closes_the_connection() -> None:
    def refuse(name: str) -> str:
        msg = f"unknown name {name}"
        raise LookupError(msg)

    async def test() -> None:
        server = Server(party_of=refuse)
        near, far = memory_pair()
        with pytest.raises(LookupError):
            await server.serve("x", far)
        assert await near.recv() == b""
        await server.aclose()

    run(test)
