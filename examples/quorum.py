"""A task sent to three clients is done when two of them completed it, in one process.

Run: python examples/quorum.py
"""

import asyncio

import rulfo
import rulfo.testing


async def train(request: rulfo.Request) -> bytes:
    return b"trained " + request.body


async def full(request: rulfo.Request) -> bytes:
    raise rulfo.Busy


async def stuck(request: rulfo.Request) -> bytes:
    await asyncio.sleep(60)  # cancelled when the call has its outcome
    return b"too late"


async def connect(
    handlers: dict[str, rulfo.Handler],
) -> tuple[rulfo.Peer, rulfo.Peer, list[asyncio.Task[None]]]:
    client, client_side = rulfo.Peer(), rulfo.Peer(handlers=handlers)
    near, far = rulfo.testing.memory_pair()
    tasks = [asyncio.create_task(client.serve(near)), asyncio.create_task(client_side.serve(far))]
    await client.wait_connected()
    await client_side.wait_connected()
    return client, client_side, tasks


def show(title: str, quorum: rulfo.Quorum) -> None:
    known = ", ".join(party.value for party in quorum.known)
    print(f"{title}: {quorum.outcome.value} ({known})")


async def main() -> None:
    kinds = {"one": [train, train, stuck], "two": [full, full, stuck], "three": [train, full, full]}
    peers: list[rulfo.Peer] = []
    tasks: list[asyncio.Task[None]] = []
    rounds: dict[str, list[rulfo.Peer]] = {}
    for name, handlers in kinds.items():
        rounds[name] = []
        for handler in handlers:
            client, other, running = await connect({"train": handler})
            rounds[name].append(client)
            peers += [client, other]
            tasks += running

    show(
        "2 of 3 trained",
        await rulfo.request_quorum(rounds["one"], "train", b"round 1", need=2, timeout=5),
    )
    show(
        "2 of 3 refused",
        await rulfo.request_quorum(rounds["two"], "train", b"round 2", need=2, timeout=5),
    )
    show(
        "1 trained, 2 refused",
        await rulfo.request_quorum(rounds["three"], "train", b"round 3", need=2, timeout=5),
    )
    stuck_round = [rounds["one"][2], rounds["two"][2]]
    show(
        "none answers",
        await rulfo.request_quorum(stuck_round, "train", b"round 4", need=1, timeout=0.2),
    )

    try:
        await rulfo.request_quorum([rounds["one"][0], rounds["one"][0]], "train", need=2, timeout=5)
    except ValueError as error:
        print(f"one party twice: ValueError: {error}")

    for peer in peers:
        await peer.aclose()
    await asyncio.gather(*tasks, return_exceptions=True)


asyncio.run(main())
