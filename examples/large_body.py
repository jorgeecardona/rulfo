"""A body of 3 MiB goes in chunks while a small request passes it, in one process.

Run: python examples/large_body.py
"""

import asyncio

import rulfo
import rulfo.testing

MIB = 1024 * 1024


async def checksum(request: rulfo.Request) -> bytes:
    return f"{len(request.body)} bytes, first {request.body[0]}, last {request.body[-1]}".encode()


async def ping(request: rulfo.Request) -> bytes:
    return b"pong"


async def connect(client: rulfo.Peer, server: rulfo.Peer) -> list[asyncio.Task[None]]:
    near, far = rulfo.testing.memory_pair()
    tasks = [asyncio.create_task(client.serve(near)), asyncio.create_task(server.serve(far))]
    await client.wait_connected()
    await server.wait_connected()
    return tasks


async def main() -> None:
    handlers = {"checksum": checksum, "ping": ping}
    big = rulfo.Config(max_bodies=2, max_body=8 * MIB, ping=0)
    small = rulfo.Config(max_bodies=2, max_body=MIB, ping=0)
    client = rulfo.Peer(config=big)
    server = rulfo.Peer(handlers=handlers, config=big)
    strict_client = rulfo.Peer(config=big)
    strict_server = rulfo.Peer(handlers=handlers, config=small)
    tasks = await connect(client, server) + await connect(strict_client, strict_server)

    body = rulfo.Body.of(bytes(range(256)) * (3 * MIB // 256))
    upload = asyncio.create_task(client.request("checksum", body, timeout=30))
    print("ping:", (await client.request("ping", timeout=5)).one().decode())
    print("checksum:", (await upload).one().decode())

    result = await strict_client.request("checksum", body, timeout=30)
    print("too large:", result.outcome.value, result.too_large)

    for peer in (client, server, strict_client, strict_server):
        await peer.aclose()
    await asyncio.gather(*tasks, return_exceptions=True)


asyncio.run(main())
