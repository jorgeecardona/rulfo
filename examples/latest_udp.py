"""The newest value of a key over UDP, with no connection: both sides in one process."""

import asyncio

import rulfo


async def main() -> None:
    # --8<-- [start:holder]
    store = rulfo.Store(max_value=1152)  # one datagram
    store.put("replicas", b"1")
    holder = await rulfo.udp_hold(("127.0.0.1", 0), store)  # port 0: any free port
    # --8<-- [end:holder]
    port = holder.address[1]

    # --8<-- [start:watcher]
    async with await rulfo.udp_watch(("127.0.0.1", port), "replicas") as watch:
        async for value in watch:
            shown = "no value" if value.body is None else value.body.decode()
            print(f"version {value.version}: {shown}")
            if value.body == b"1":
                store.put("replicas", b"3")
            elif value.body == b"3":
                store.remove("replicas")
            else:
                break
    # --8<-- [end:watcher]
    await holder.aclose()


asyncio.run(main())
