"""``Peer.open`` and ``Request.pieces``: a body that is written while it is read."""

from __future__ import annotations

import asyncio

import pytest

from rulfo import (
    BodyCut,
    BodyEnded,
    BodyFailed,
    BodyOverflow,
    Call,
    CallError,
    Config,
    Outcome,
    Peer,
    Request,
)
from rulfo.testing import memory_pair
from test_body_peer import Cutting
from test_peer_asyncio import run, until, wired

MIB = 1024 * 1024
ON = Config(max_bodies=2, ping=0, body_bytes=8 * MIB, chunk=64 * 1024)
AUDIO = 1600  # bytes in 50 ms of 16 kHz, 16 bit sound: 32000 bytes in each second


async def write_for_ever(call: Call, size: int = AUDIO, written: list[int] | None = None) -> None:
    while True:
        await call.write(bytes(size))
        if written is not None:
            written[0] += size
        await asyncio.sleep(0)


async def write_nowait_for_ever(call: Call) -> None:
    while True:
        call.write_nowait(bytes(64 * 1024))
        await asyncio.sleep(0)


async def count(request: Request) -> bytes:
    """Reads the pieces, and replies with the seconds that it has heard."""
    heard = 0
    seconds = 0
    async for piece in request.pieces():
        heard += len(piece)
        while heard >= 32000 * (seconds + 1):
            seconds += 1
            await request.reply(f"{seconds} s".encode())
    return f"total {heard}".encode()


def test_a_minute_of_audio_is_read_while_it_is_sent_and_text_comes_back() -> None:
    async def scenario() -> None:
        async with wired({"listen": count}, ON, ON) as wire:
            async with wire.client.open("listen", timeout=60) as call:
                heard: list[bytes] = []

                async def read_text() -> None:
                    heard.extend([reply.body async for reply in call.replies])

                reading = asyncio.create_task(read_text())
                for _ in range(60 * 32000 // AUDIO):
                    await call.write(bytes(AUDIO))
                await call.end()
                result = await call.result()
                await reading
            assert result.outcome is Outcome.COMPLETED
            assert heard[0] == b"1 s"
            assert heard[-2:] == [b"60 s", b"total 1920000"]
            assert len(heard) == 61
            assert wire.server.held_bytes == 0

    run(scenario)


def test_a_cut_fails_the_writer_and_the_reader_and_the_handler_keeps_what_it_read() -> None:
    async def scenario() -> None:
        kept: list[int] = []
        failed = asyncio.Event()

        async def listen(request: Request) -> None:
            heard = 0
            try:
                async for piece in request.pieces():
                    heard += len(piece)
            except BodyFailed:
                kept.append(heard)
                failed.set()

        client = Peer(config=ON)
        server = Peer(handlers={"listen": listen}, config=ON)
        left, right = memory_pair()
        cutting = Cutting(left, quota=100_000)
        tasks = [
            asyncio.create_task(client.serve(cutting)),  # type: ignore[arg-type]
            asyncio.create_task(server.serve(right)),
        ]
        await client.wait_connected()
        async with client.open("listen", timeout=30) as call:
            with pytest.raises(BodyCut) as caught:
                await write_for_ever(call)
        assert caught.value.started is True
        await asyncio.wait_for(failed.wait(), 5)
        assert 0 < kept[0] <= 100_000
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.aclose()
        await server.aclose()

    run(scenario)


def test_a_handler_that_does_not_read_makes_the_writer_wait() -> None:
    async def scenario() -> None:
        release = asyncio.Event()

        async def slow(request: Request) -> bytes:
            await release.wait()
            heard = 0
            async for piece in request.pieces():
                heard += len(piece)
            return str(heard).encode()

        config = Config(max_bodies=2, ping=0, chunk=64 * 1024, stream_buffer=256 * 1024)
        async with wired({"slow": slow}, config, config) as wire:
            async with wire.client.open("slow", timeout=30) as call:
                written = [0]
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(write_for_ever(call, 64 * 1024, written), 0.3)
                written = written[0]
                # The window of the protocol and the buffer of the writer hold it: no more.
                assert written <= MIB + 256 * 1024 + 64 * 1024
                release.set()
                await call.write(bytes(64 * 1024))
                await call.end()
                result = await call.result()
            assert result.one() == str(written + 64 * 1024).encode()

    run(scenario)


def test_write_nowait_fails_the_body_when_there_is_no_room() -> None:
    async def scenario() -> None:
        cancelled = asyncio.Event()

        async def stuck(request: Request) -> None:
            try:
                await asyncio.Event().wait()  # never reads
            except asyncio.CancelledError:
                cancelled.set()
                raise

        config = Config(max_bodies=2, ping=0, chunk=64 * 1024, stream_buffer=128 * 1024)
        async with wired({"stuck": stuck}, config, config) as wire:
            async with wire.client.open("stuck", timeout=30) as call:
                with pytest.raises(BodyOverflow):
                    await write_nowait_for_ever(call)
            await asyncio.wait_for(cancelled.wait(), 5)  # the other side was told to stop

    run(scenario)


def test_a_handler_that_returns_early_ends_the_writer() -> None:
    async def scenario() -> None:
        async def first(request: Request) -> bytes:
            async for piece in request.pieces():
                return piece[:3]
            return b""

        async with wired({"first": first}, ON, ON) as wire:
            async with wire.client.open("first", timeout=30) as call:
                with pytest.raises(BodyEnded) as caught:
                    await write_for_ever(call)
                assert caught.value.result.outcome is Outcome.COMPLETED
                assert caught.value.result.replies[0].body == b"\x00\x00\x00"
            assert wire.server.held_bytes == 0

    run(scenario)


def test_leaving_the_block_without_the_outcome_stops_the_handler() -> None:
    async def scenario() -> None:
        cancelled = asyncio.Event()
        reading = asyncio.Event()

        async def listen(request: Request) -> None:
            try:
                async for _ in request.pieces():
                    reading.set()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async with wired({"listen": listen}, ON, ON) as wire:
            async with wire.client.open("listen", timeout=30) as call:
                await call.write(bytes(AUDIO))
                await asyncio.wait_for(reading.wait(), 5)
            await asyncio.wait_for(cancelled.wait(), 5)
            await until(lambda: wire.server.held_bytes == 0)

    run(scenario)


def test_a_refused_stream_is_busy_and_never_started() -> None:
    async def scenario() -> None:
        async def listen(request: Request) -> None:
            async for _ in request.pieces():
                pass

        small = Config(max_bodies=2, ping=0, max_running=0)
        async with (
            wired({"listen": listen}, ON, small) as wire,
            wire.client.open("listen", timeout=30) as call,
        ):
            with pytest.raises(BodyEnded) as caught:
                await write_for_ever(call)
            assert caught.value.result.outcome is Outcome.BUSY

    run(scenario)


def test_a_side_that_takes_no_chunks_fails_the_call() -> None:
    async def scenario() -> None:
        async with wired({"listen": count}, ON, Config(ping=0)) as wire:
            with pytest.raises(CallError, match="takes no bodies in chunks"):
                async with wire.client.open("listen", timeout=30):
                    pass

    run(scenario)


def test_a_request_with_a_body_has_no_pieces() -> None:
    async def scenario() -> None:
        async def plain(request: Request) -> bytes:
            with pytest.raises(RuntimeError, match="not streamed"):
                request.pieces()
            return b"ok"

        async with wired({"plain": plain}, ON, ON) as wire:
            assert (await wire.client.request("plain", b"x", timeout=5)).one() == b"ok"

    run(scenario)
