"""A body of unknown length, such as live audio, is read while it is written, in one process.

Run: python examples/stream_body.py
"""

import asyncio

import rulfo
import rulfo.testing

SECOND = 32000  # bytes of 16 kHz sound, 16 bit, in one second
PIECE = 1600  # what the microphone gives each time: 50 ms


async def transcribe(request: rulfo.Request) -> bytes:
    heard = 0
    seconds = 0
    async for piece in request.pieces():
        heard += len(piece)
        while heard >= SECOND * (seconds + 1):
            seconds += 1
            await request.reply(f"heard {seconds} s".encode())
    return f"done after {heard} bytes".encode()


async def main() -> None:
    config = rulfo.Config(max_bodies=1, ping=0)
    client = rulfo.Peer(config=config)
    server = rulfo.Peer(handlers={"transcribe": transcribe}, config=config)
    near, far = rulfo.testing.memory_pair()
    serving = [asyncio.create_task(client.serve(near)), asyncio.create_task(server.serve(far))]
    await client.wait_connected()

    async with client.open("transcribe", timeout=60) as call:

        async def show() -> None:
            async for reply in call.replies:
                print(reply.body.decode())

        reading = asyncio.create_task(show())
        for _ in range(3 * SECOND // PIECE):
            await call.write(bytes(PIECE))
        await call.end()
        await call.result()
        await reading

    await client.aclose()
    await server.aclose()
    await asyncio.gather(*serving, return_exceptions=True)


asyncio.run(main())
