"""``Server.request_one``: one task for one of several workers."""

from __future__ import annotations

import asyncio
import itertools

import pytest

from rulfo import Busy, Outcome, Peer, PeerClosed, Request, Result, Server
from test_peer_asyncio import Gate, run, until
from test_server import Net, network

KEY = "task"
BEHAVIORS = ("runs", "busy", "no-handler", "away", "hangs")


class Worker:
    """A party that handles the task in one way, and counts what it ran."""

    def __init__(self, name: str, behavior: str) -> None:
        self.name = name
        self.behavior = behavior
        self.ran = 0
        self.asked = 0
        self.gate = Gate()
        handlers = {} if behavior == "no-handler" else {KEY: self.handle}
        self.peer = Peer(handlers=handlers)

    async def handle(self, request: Request) -> bytes:
        self.asked += 1
        if self.behavior == "busy":
            raise Busy
        self.ran += 1
        if self.behavior == "hangs":
            await self.gate(request)
        return self.name.encode()


async def hire(net: Net, server: Server, *behaviors: str) -> list[Worker]:
    workers = [Worker(f"w{i}", behavior) for i, behavior in enumerate(behaviors)]
    for worker in workers:
        net.peer(worker.peer)
        if worker.behavior != "away":
            await net.join(server, worker.name, worker.peer)
    return workers


def names(workers: list[Worker]) -> list[str]:
    return [worker.name for worker in workers]


def body(result: Result) -> bytes:
    return b"".join(reply.body for reply in result.replies)


def expected(behaviors: tuple[str, ...]) -> tuple[Outcome, int | None]:
    """The outcome and the worker that ran the task, from the rules."""
    for i, behavior in enumerate(behaviors):
        if behavior == "runs":
            return Outcome.COMPLETED, i
        if behavior == "hangs":
            return Outcome.EXPIRED, i
    return (Outcome.BUSY if "busy" in behaviors else Outcome.UNROUTABLE), None


async def check_mix(behaviors: tuple[str, ...]) -> None:
    server = Server()
    async with network(server) as net:
        workers = await hire(net, server, *behaviors)
        outcome, runner = expected(behaviors)
        # Only a task that nobody finishes waits for its deadline: the others get a long one,
        # so a slow machine changes no outcome.
        timeout = 2 if outcome is Outcome.EXPIRED else 600
        result = await server.request_one(names(workers), KEY, timeout=timeout)
        assert result.outcome is outcome, behaviors
        ran = [w.ran for w in workers]
        assert ran == [int(i == runner) for i in range(len(workers))], behaviors
        if outcome is Outcome.COMPLETED:
            assert body(result) == f"w{runner}".encode(), behaviors


@pytest.mark.parametrize("count", [1, 2, 3])
def test_every_mix_of_workers_runs_the_task_at_most_once(count: int) -> None:
    async def test() -> None:
        # All mixes at once: they wait for their deadlines together.
        mixes = itertools.product(BEHAVIORS, repeat=count)
        await asyncio.gather(*(check_mix(behaviors) for behaviors in mixes))

    run(test)


def test_tasks_go_to_the_workers_in_turn() -> None:
    async def test() -> None:
        server = Server()
        async with network(server) as net:
            workers = await hire(net, server, "runs", "runs", "runs")
            took = [
                body(await server.request_one(names(workers), KEY, timeout=1)) for _ in range(5)
            ]
            assert took == [b"w0", b"w1", b"w2", b"w0", b"w1"]

    run(test)


def test_the_turn_goes_on_after_the_worker_that_took_a_passed_on_task() -> None:
    async def test() -> None:
        server = Server()
        async with network(server) as net:
            workers = await hire(net, server, "busy", "runs", "runs")
            took = [
                body(await server.request_one(names(workers), KEY, timeout=1)) for _ in range(3)
            ]
            assert took == [b"w1", b"w2", b"w1"]
            assert workers[0].asked == 2

    run(test)


def test_each_key_has_its_own_turn() -> None:
    async def test() -> None:
        server = Server()
        async with network(server) as net:
            asked: list[tuple[str, str]] = []
            for name in ("a", "b"):

                async def note(request: Request, name: str = name) -> None:
                    asked.append((request.key, name))

                await net.join(server, name, net.peer(Peer(handlers={"x": note, "y": note})))
            for key in ("x", "y", "x", "y"):
                await server.request_one(["a", "b"], key, timeout=1)
            assert asked == [("x", "a"), ("y", "a"), ("x", "b"), ("y", "b")]

    run(test)


def test_tasks_that_start_together_go_to_different_workers() -> None:
    async def test() -> None:
        server = Server()
        async with network(server) as net:
            workers = await hire(net, server, "hangs", "hangs")
            calls = [
                asyncio.create_task(server.request_one(names(workers), KEY, timeout=1))
                for _ in range(2)
            ]
            await until(lambda: [w.ran for w in workers] == [1, 1])
            for worker in workers:
                worker.gate.open.set()
            results = await asyncio.gather(*calls)
            assert sorted(r.replies[-1].body for r in results) == [b"w0", b"w1"]

    run(test)


def test_a_name_given_twice_is_asked_once() -> None:
    async def test() -> None:
        server = Server()
        async with network(server) as net:
            workers = await hire(net, server, "busy")
            result = await server.request_one(["w0", "w0"], KEY, timeout=1)
            assert result.outcome is Outcome.BUSY
            assert workers[0].asked == 1

    run(test)


def test_every_offer_has_the_same_id_and_deadline() -> None:
    async def test() -> None:
        server = Server()
        async with network(server) as net:
            seen: list[tuple[bytes, float]] = []

            async def refuse(request: Request) -> None:
                seen.append((request.id, request.remaining()))
                await asyncio.sleep(0.1)
                raise Busy

            for name in ("a", "b"):
                await net.join(server, name, net.peer(Peer(handlers={KEY: refuse})))
            result = await server.request_one(["a", "b"], KEY, timeout=2)
            assert result.outcome is Outcome.BUSY
            assert seen[0][0] == seen[1][0]
            assert seen[1][1] < seen[0][1] - 0.05  # the time of the first offer is gone
            await server.request_one(["a"], KEY, timeout=2)
            assert seen[2][0] != seen[0][0]

    run(test)


def test_a_worker_that_leaves_during_its_task_gets_no_successor() -> None:
    async def test() -> None:
        server = Server()
        async with network(server) as net:
            first, second = Worker("w0", "hangs"), Worker("w1", "runs")
            connection = await net.join(server, "w0", net.peer(first.peer))
            await net.join(server, "w1", net.peer(second.peer))
            call = asyncio.create_task(server.request_one(["w0", "w1"], KEY, timeout=1))
            await until(lambda: first.ran == 1)
            await connection.end()
            assert (await call).outcome is Outcome.EXPIRED
            assert second.asked == 0

    run(test)


def test_cancelling_the_call_cancels_the_handler_of_the_worker_that_has_the_task() -> None:
    async def test() -> None:
        server = Server()
        async with network(server) as net:
            workers = await hire(net, server, "busy", "hangs", "runs")
            # A long deadline: only the STOP can cancel the handler during the test.
            call = asyncio.create_task(server.request_one(names(workers), KEY, timeout=600))
            await until(lambda: workers[1].ran == 1)
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            await until(lambda: workers[1].gate.cancelled)
            assert workers[2].asked == 0

    run(test)


def test_no_name_gives_unroutable() -> None:
    async def test() -> None:
        server = Server()
        assert (await server.request_one([], KEY, timeout=1)).outcome is Outcome.UNROUTABLE
        assert (await server.request_one(["no"], KEY, timeout=1)).outcome is Outcome.UNROUTABLE

    run(test)


def test_bad_arguments_are_refused_also_with_no_worker() -> None:
    async def test() -> None:
        server = Server()
        with pytest.raises(TypeError):
            await server.request_one("worker", KEY, timeout=1)
        with pytest.raises(ValueError, match="key"):
            await server.request_one([], "", timeout=1)
        with pytest.raises(ValueError, match="timeout"):
            await server.request_one([], KEY, timeout=0)

    run(test)


def test_aclose_ends_the_call_and_offers_to_no_other_worker() -> None:
    async def test() -> None:
        server = Server()
        async with network(server) as net:
            workers = await hire(net, server, "hangs", "runs")
            call = asyncio.create_task(server.request_one(names(workers), KEY, timeout=5))
            await until(lambda: workers[0].ran == 1)
            await server.aclose()
            with pytest.raises(PeerClosed):
                await call
            assert workers[1].asked == 0
            with pytest.raises(PeerClosed):
                await server.request_one(names(workers), KEY, timeout=1)

    run(test)


def test_keys_that_nothing_handles_leave_nothing_behind() -> None:
    async def test() -> None:
        server = Server()
        async with network(server) as net:
            await hire(net, server, "runs")
            for key in ("a", "b", "c"):
                result = await server.request_one(["w0"], key, timeout=600)
                assert result.outcome is Outcome.UNROUTABLE
            assert not server._offered  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    run(test)
