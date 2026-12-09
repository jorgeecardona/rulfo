"""The C example sends a streamed body over a unix socket with poll(), to a Python ``Peer``."""

from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
from pathlib import Path

import pytest

from rulfo import Config, Peer, Request, StreamTransport

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

pytestmark = pytest.mark.skipif(shutil.which("cc") is None, reason="needs a C compiler")


async def heard(request: Request) -> bytes:
    """Replies each time 16000 more bytes arrived, and at the end."""
    total = 0
    marks = 0
    async for piece in request.pieces():
        total += len(piece)
        while total >= 16000 * (marks + 1):
            marks += 1
            await request.reply(f"{16000 * marks} bytes".encode())
    return f"total {total}".encode()


def shown() -> str:
    text = (DOCS / "large-bodies.md").read_text()
    found = re.search(r"```text\n(.*?)```", text[text.index("The C program prints") :], re.DOTALL)
    assert found is not None
    return found[1]


def test_the_c_program_streams_audio_and_reads_text_while_it_sends() -> None:
    async def scenario(directory: Path) -> str:
        program = directory / "stream_poll"
        compiler = shutil.which("cc") or "cc"
        build = await asyncio.create_subprocess_exec(
            compiler,
            "-std=c11",
            "-Wall",
            "-Werror",
            f"-I{ROOT / 'core' / 'include'}",
            str(ROOT / "examples" / "stream_poll.c"),
            str(ROOT / "core" / "src" / "frame.c"),
            str(ROOT / "core" / "src" / "peer.c"),
            "-o",
            str(program),
        )
        assert await build.wait() == 0
        server = Peer(handlers={"listen": heard}, config=Config(max_bodies=1, ping=0))
        path = str(directory / "socket")

        async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await server.serve(StreamTransport(reader, writer))

        listening = await asyncio.start_unix_server(accept, path)
        async with asyncio.timeout(60):
            process = await asyncio.create_subprocess_exec(
                str(program), path, "40", stdout=asyncio.subprocess.PIPE
            )
            output, _ = await process.communicate()
        assert process.returncode == 0
        await server.aclose()
        listening.close()
        await listening.wait_closed()
        return output.decode()

    with tempfile.TemporaryDirectory() as name:
        assert asyncio.run(scenario(Path(name))) == shown()
