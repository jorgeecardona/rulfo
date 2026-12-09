"""``Peer`` and ``Server`` send a ``Body`` in chunks: resume, limits, stop, other messages."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from rulfo import (
    Body,
    BodyChanged,
    CallError,
    Config,
    Outcome,
    Peer,
    Request,
    Server,
)
from rulfo.testing import memory_pair
from test_peer_asyncio import run, until, wired

MIB = 1024 * 1024
SIZE = 5 * MIB + 321
BODY = bytes(index % 251 for index in range(SIZE))
ON = Config(max_bodies=2, max_body=8 * MIB, body_bytes=16 * MIB, chunk=64 * 1024, ping=0)


async def take(request: Request) -> bytes:
    return str(len(request.body)).encode() + b":" + request.body[:4] + request.body[-4:]


def test_a_body_in_chunks_reaches_the_handler_whole() -> None:
    async def scenario() -> None:
        async with wired({"take": take}, ON, ON) as wire:
            result = await wire.client.request("take", Body.of(BODY), timeout=10)
            assert result.outcome is Outcome.COMPLETED
            assert result.one() == str(SIZE).encode() + b":" + BODY[:4] + BODY[-4:]
            assert wire.server.held_bytes == 0

    run(scenario)


def test_a_body_above_max_body_is_refused_and_says_so() -> None:
    async def scenario() -> None:
        small = Config(max_bodies=2, max_body=MIB, ping=0)
        async with wired({"take": take}, ON, small) as wire:
            result = await wire.client.request("take", Body.of(BODY), timeout=10)
            assert (result.outcome, result.too_large) == (Outcome.BUSY, True)

    run(scenario)


def test_a_side_that_takes_no_chunks_fails_the_call() -> None:
    async def scenario() -> None:
        async with wired({"take": take}, ON, Config(ping=0)) as wire:
            with pytest.raises(CallError, match="takes no bodies in chunks"):
                await wire.client.request("take", Body.of(BODY), timeout=10)
        async with wired({"take": take}, Config(ping=0), ON) as wire:
            with pytest.raises(CallError, match="max_bodies"):
                await wire.client.request("take", Body.of(BODY), timeout=10)

    run(scenario)


def test_request_copy_takes_bytes_only() -> None:
    async def scenario() -> None:
        async with wired({"take": take}, ON, ON) as wire:
            with pytest.raises(TypeError, match="Body"):
                await wire.client.request_copy(
                    bytes(16),
                    "take",
                    Body.of(BODY),  # pyright: ignore[reportArgumentType]
                    deadline_ms=10**12,
                    sent_before=False,
                )

    run(scenario)


def test_other_messages_go_between_the_chunks() -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        async def slow(request: Request) -> bytes:
            started.set()
            return b"done"

        async def quick(request: Request) -> bytes:
            return request.body

        async with wired({"slow": slow, "quick": quick}, ON, ON) as wire:
            big = asyncio.create_task(wire.client.request("slow", Body.of(BODY), timeout=10))
            await until(lambda: wire.server.held_bytes > 0)
            assert not started.is_set()
            answer = await wire.client.request("quick", b"ping", timeout=10)
            assert answer.one() == b"ping"
            assert not started.is_set()  # the small request passed the body
            assert (await big).one() == b"done"

    run(scenario)


class Cutting:
    """A transport that fails after it sent ``quota`` bytes."""

    def __init__(self, inner: object, quota: int) -> None:
        self._inner: object = inner
        self.quota = quota
        self.sent = 0

    async def send(self, data: bytes) -> None:
        if self.sent + len(data) > self.quota:
            await self.close()
            raise ConnectionResetError("cut")
        self.sent += len(data)
        await self._inner.send(data)  # type: ignore[attr-defined]

    async def recv(self) -> bytes:
        return await self._inner.recv()  # type: ignore[attr-defined]

    async def close(self) -> None:
        await self._inner.close()  # type: ignore[attr-defined]


def test_a_cut_in_the_middle_goes_on_and_the_handler_runs_once() -> None:
    async def scenario() -> None:
        runs: list[int] = []

        async def count(request: Request) -> bytes:
            runs.append(len(request.body))
            return b"ok"

        client = Peer(config=ON)
        server = Peer(handlers={"count": count}, config=ON)

        def connect(quota: int) -> tuple[Cutting, list[asyncio.Task[None]]]:
            left, right = memory_pair()
            cutting = Cutting(left, quota)
            tasks = [
                asyncio.create_task(client.serve(cutting)),  # type: ignore[arg-type]
                asyncio.create_task(server.serve(right)),
            ]
            return cutting, tasks

        first, tasks = connect(2 * MIB)
        call = asyncio.create_task(client.request("count", Body.of(BODY), timeout=10))
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        await asyncio.gather(*tasks, return_exceptions=True)
        assert not runs
        held = server.held_bytes
        assert held == SIZE  # the room of the whole body, kept until it is whole
        second, tasks = connect(10**12)
        result = await call
        assert result.outcome is Outcome.COMPLETED
        assert runs == [SIZE]
        window = 2 * 64 * 1024  # the chunks that were on the way when the first one was cut
        assert second.sent <= SIZE - first.sent + window + 4096
        await client.aclose()
        await server.aclose()
        await asyncio.gather(*tasks, return_exceptions=True)

    run(scenario)


def test_a_call_that_is_cancelled_in_the_middle_drops_the_bytes_that_were_held() -> None:
    async def scenario() -> None:
        async with wired({"take": take}, ON, ON) as wire:
            call = asyncio.create_task(wire.client.request("take", Body.of(BODY), timeout=10))
            await until(lambda: wire.server.held_bytes > 0)
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            await until(lambda: wire.server.held_bytes == 0)
            assert wire.server.idle

    run(scenario)


def test_a_file_that_changes_in_the_middle_fails_the_call(tmp_path: Path) -> None:
    async def scenario() -> None:
        path = tmp_path / "weights"
        path.write_bytes(BODY)
        body = Body.file(path)
        async with wired({"take": take}, ON, ON) as wire:
            call = asyncio.create_task(wire.client.request("take", body, timeout=10))
            await until(lambda: wire.server.held_bytes > 0)
            path.write_bytes(BODY + b"!")
            with pytest.raises(BodyChanged):
                await call
            await until(lambda: wire.server.held_bytes == 0)

    run(scenario)


def test_a_server_sends_a_body_to_a_name_and_shares_the_room() -> None:
    async def scenario() -> None:
        server = Server(config=ON)
        client = Peer(handlers={"take": take}, config=ON)
        left, right = memory_pair()
        tasks = [
            asyncio.create_task(server.serve("worker", left)),
            asyncio.create_task(client.serve(right)),
        ]
        await client.wait_connected()
        await until(lambda: "worker" in server.connected)
        result = await server.request("worker", "take", Body.of(BODY), timeout=10)
        assert result.one().startswith(str(SIZE).encode())
        assert (await server.request_one(["worker"], "take", Body.of(BODY), timeout=10)).one()
        async with server.stream("worker", "take", Body.of(BODY), timeout=10) as replies:
            assert [reply.body async for reply in replies]
        await server.aclose()
        await client.aclose()
        await asyncio.gather(*tasks, return_exceptions=True)

    run(scenario)
