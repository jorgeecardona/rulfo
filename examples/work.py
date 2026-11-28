"""One task for one of several workers. A worker that is busy passes it on."""

from __future__ import annotations

import asyncio

import rulfo
from rulfo.testing import memory_pair

WORKERS = ("worker-1", "worker-2", "worker-3")


def worker(name: str, *, full: bool = False) -> rulfo.Peer:
    async def resize(request: rulfo.Request) -> bytes:
        if full:
            raise rulfo.Busy  # before any work: the next worker gets the task
        return f"{name} resized {request.body.decode()}".encode()

    return rulfo.Peer(handlers={"resize": resize})


async def main() -> None:
    server = rulfo.Server()
    peers = [worker("worker-1"), worker("worker-2", full=True), worker("worker-3")]
    tasks: list[asyncio.Task[None]] = []
    for name, peer in zip(WORKERS, peers, strict=True):
        near, far = memory_pair()
        tasks += [asyncio.create_task(peer.serve(near))]
        tasks += [asyncio.create_task(server.serve(name, far))]
    for peer in peers:
        await peer.wait_connected()
    # Server has no call that waits for a name: look at ``connected``.
    while len(server.connected) < len(WORKERS):  # noqa: ASYNC110
        await asyncio.sleep(0.001)

    for image in ("a.png", "b.png", "c.png"):
        result = await server.request_one(WORKERS, "resize", image.encode(), timeout=5)
        print(result.outcome.value, result.replies[0].body.decode())
    print((await server.request_one(["worker-2"], "resize", b"d.png", timeout=5)).outcome.value)

    await server.aclose()
    for peer in peers:
        await peer.aclose()
    await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
