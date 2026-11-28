"""The newest value of a key: a server puts values, and a client watches the key.

Run: python examples/latest.py
"""

import asyncio

import rulfo
from rulfo.testing import memory_pair


def shown(value: rulfo.Value) -> str:
    text = "no value" if value.body is None else value.body.decode()
    return f"version {value.version}: {text}"


async def main() -> None:
    # --8<-- [start:holder]
    server = rulfo.Server(store=rulfo.Store())
    server.put("desired/web", b"replicas=1")  # no await: put never waits for a watcher
    # --8<-- [end:holder]

    client = rulfo.Peer()
    near, far = memory_pair()
    tasks = [
        asyncio.create_task(client.serve(near)),
        asyncio.create_task(server.serve("agent-1", far)),
    ]

    # --8<-- [start:watcher]
    watch = client.watch("desired/web")
    async for value in watch:
        print(shown(value))
        if value.version == 1:
            for replicas in (2, 3, 4):  # three changes while this loop is busy
                server.put("desired/web", f"replicas={replicas}".encode())
        elif value.body is not None:
            server.remove("desired/web")
        else:
            break
    # --8<-- [end:watcher]

    await server.aclose()
    await asyncio.gather(*tasks)
    assert watch.value is not None
    print(f"connection ended: live={watch.live}, still {shown(watch.value)}")
    watch.close()
    await client.aclose()


asyncio.run(main())
