"""Replies one at a time: the handler sends lines, the caller prints each as it arrives.

Run: python examples/stream.py
"""

import asyncio

import rulfo
from rulfo.testing import memory_pair


async def logs(request: rulfo.Request) -> None:
    for number in range(1, 1001):
        await request.reply(f"{request.body.decode()} line {number}".encode())


async def main() -> None:
    caller, worker = rulfo.Peer(), rulfo.Peer(handlers={"logs": logs})
    near, far = memory_pair()
    tasks = [asyncio.create_task(caller.serve(near)), asyncio.create_task(worker.serve(far))]
    await caller.wait_connected()

    async with caller.stream("logs", b"web", timeout=10) as replies:
        async for reply in replies:
            if reply.number < 3:
                print(reply.body.decode())
    assert replies.outcome is not None  # the loop ended: the request has its outcome
    print(f"outcome: {replies.outcome.value}")

    await caller.aclose()
    await worker.aclose()
    await asyncio.gather(*tasks)


asyncio.run(main())
