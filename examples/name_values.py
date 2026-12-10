"""A value for one name: each node watches "sync" and gets only its own value.

Run: python examples/name_values.py
"""

import asyncio

import rulfo
from rulfo.testing import memory_pair


async def main() -> None:
    # --8<-- [start:holder]
    server = rulfo.Server(name_stores=rulfo.NameStores())
    server.put("sync", b"containers of node-1", name="node-1")
    server.put("sync", b"containers of node-2", name="node-2")  # before node-2 connects
    # --8<-- [end:holder]
    tasks: list[asyncio.Task[None]] = []

    def join(name: str) -> rulfo.Peer:
        peer = rulfo.Peer()
        near, far = memory_pair()
        tasks.append(asyncio.create_task(peer.serve(near)))
        # Your program checked the name before this line. rulfo does not.
        tasks.append(asyncio.create_task(server.serve(name, far)))
        return peer

    node_1, node_2 = join("node-1"), join("node-2")

    # --8<-- [start:watcher]
    mine = node_1.watch("sync")  # the key has no name in it
    print(f"node-1: {(await mine.get()).body!r}")
    print(f"node-2: {(await node_2.watch('sync').get()).body!r}")

    # node-1 asks for a key that only node-2 has. It gets "no value", as for any unknown key.
    server.put("certificate", b"secret of node-2", name="node-2")
    print(f"node-1 asks for the certificate: {(await node_1.watch('certificate').get()).body!r}")
    # --8<-- [end:watcher]

    server.remove("sync", name="node-1")
    async for value in mine:
        if value.body is None:
            print("node-1: no value")
            break
    print(f"names with values: {server.names_with_values}")

    await node_1.aclose()
    await node_2.aclose()
    await server.aclose()
    await asyncio.gather(*tasks, return_exceptions=True)


asyncio.run(main())
