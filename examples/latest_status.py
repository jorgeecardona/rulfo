"""The other direction: a worker holds its status, and the server watches it by name.

Run: python examples/latest_status.py
"""

import asyncio

import rulfo
from rulfo.testing import memory_pair


async def main() -> None:
    server = rulfo.Server()
    # Before the worker connects. The watch is sent when it does.
    status = server.watch("worker-1", "status")

    worker = rulfo.Peer(store=rulfo.Store())
    worker.put("status", b"starting")
    near, far = memory_pair()
    tasks = [
        asyncio.create_task(worker.serve(near)),
        asyncio.create_task(server.serve("worker-1", far)),
    ]

    first = await status.get()  # waits for the connection and for the first value
    print(f"worker-1: {first.body!r} live={status.live}")

    worker.put("status", b"ready")
    async for value in status:
        if value.body == b"ready":
            print(f"worker-1: {value.body!r}")
            break

    status.close()  # or the server keeps the Peer of worker-1 for ever
    await worker.aclose()
    await server.aclose()
    await asyncio.gather(*tasks)


asyncio.run(main())
