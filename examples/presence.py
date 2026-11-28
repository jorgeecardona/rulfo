"""Who is connected: the server keeps the names under a key, and a client watches it.

Run: python examples/presence.py
"""

import asyncio
import json

import rulfo
from rulfo.testing import memory_pair


async def main() -> None:
    server = rulfo.Server(presence_key="connected")
    tasks: list[asyncio.Task[None]] = []

    def join(name: str, peer: rulfo.Peer) -> rulfo.Transport:
        near, far = memory_pair()
        tasks.append(asyncio.create_task(peer.serve(near)))
        tasks.append(asyncio.create_task(server.serve(name, far)))
        return near

    dashboard, worker = rulfo.Peer(), rulfo.Peer()
    watch = dashboard.watch("connected")
    join("dashboard", dashboard)

    connection = None
    async for value in watch:
        assert value.body is not None
        names = json.loads(value.body)
        print(names)
        if names == ["dashboard"] and connection is None:
            connection = join("worker-1", worker)
        elif "worker-1" in names:
            assert connection is not None
            await connection.close()  # the worker goes away
        elif connection is not None:
            break

    await dashboard.aclose()
    await worker.aclose()
    await server.aclose()
    await asyncio.gather(*tasks, return_exceptions=True)


asyncio.run(main())
