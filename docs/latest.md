# latest

Use `latest` when one side has a value for a key and the other side needs the newest one: a
desired state, a setting, a status. The side with the value calls `put`. The other side calls
`watch` and gets the value of now, and then each newer one.

A watcher that is slow gets fewer values, never an older one. Nothing is queued for it. For
messages that must all arrive, send a [request](python.md#send-a-request).

The rules are in [Operations](operations.md#latest). Blocks with a file name above them are
complete programs from
[`examples/`](https://gitlab.com/cardona-oss/rulfo/-/tree/main/examples): a test runs each one.

## Put a value

Give the `Server` or the `Peer` a `Store`, and call `put`:

```python
--8<-- "examples/latest.py:holder"
```

- `put` returns the version of the change: 1, 2, 3 and so on, for all keys of the store
  together.
- `put` and `remove` do not wait and are not coroutines. They change the store and return.
- `server.remove(key)` makes the key have no value. Watchers get that as a value, too.
- A `Server` has one store for all its clients. Each client that watches a key gets its value.
  For a value that only one name may read, see [A value for one name](#a-value-for-one-name).
- Without `store=`, `put` raises `RuntimeError`, and the other side cannot watch.

## Watch a key

On the other side, call `watch` and loop over it:

```python
--8<-- "examples/latest.py:watcher"
```

`examples/latest.py` has both sides in one process. It prints:

```text
version 1: replicas=1
version 4: replicas=4
version 5: no value
connection ended: live=False, still version 5: no value
```

- The loop starts with the value that the holder has now. A key that never had a value gives
  "no value" at once: `value.body` is None.
- Versions 2 and 3 are skipped. The holder sends the value of the moment when the connection
  has room, and the `Watch` keeps one value.
- `watch` does not wait and needs no connection. The watch is sent when there is one.
- Call `watch.close()` when the program does not need the key any more. An open watch takes
  one of `Config.max_watches` (64).

## Read a watch

| Use | What it does |
|---|---|
| `async for value in watch` | Gives each value that arrives. Slow work in the loop skips values. |
| `await watch.get()` | Returns the value when it is live: at once, or after the next one arrived. |
| `watch.value` | The newest value that arrived, without waiting. None before the first one. |
| `watch.live` | Whether `watch.value` arrived on the connection of now. |

- "Live" does not say that the holder has no newer value. It says that the value is from this
  connection, not from an earlier one.
- `get` and the loop have no timeout. Limit a wait with `asyncio.timeout`. A wait that is
  cancelled loses no value.
- `get` does not move the loop on: a loop that starts after a `get` gives that value again.
- Use one loop for one `Watch`. For a second loop, call `watch` again.

## Watch a client from the server

Each side can hold values, watch, or both. Here a worker holds its status, and the server
watches it by name:

```python
--8<-- "examples/latest_status.py"
```

`examples/latest_status.py` prints:

```text
worker-1: b'starting' live=True
worker-1: b'ready'
```

`Server.watch` works before the name connects. The server keeps the `Peer` of that name until
`close`, so close the watches of clients that will not come back.

## A value for one name

With one store, every name can watch every key. Give the `Server` a `name_stores` when each
name has its own value, and no name may read the value of another one:

```python
--8<-- "examples/name_values.py:holder"
```

- Each name has a store of its own. A watch reads only the store of the name that your program
  passed to `serve`.
- `node-1` and `node-2` both call `watch("sync")`. Each one gets its own value.
- A key that only another name has gives "no value", as a key that nobody has.

[A value for one name](server.md#a-value-for-one-name) has the whole example, what is
protected and what is not, and the limits.

## Over UDP

Use `udp_watch` when the other machine must get the value and there is no connection to keep
open. The network can lose, repeat and reorder packets.

The side with the value:

```python
--8<-- "examples/latest_udp.py:holder"
```

The side that needs it:

```python
--8<-- "examples/latest_udp.py:watcher"
```

`examples/latest_udp.py` prints:

```text
version 1: 1
version 2: 3
version 3: no value
```

- A value is at most 1152 bytes: pass `Store(max_value=1152)`.
- The datagrams are not encrypted and not authenticated. Anyone who can send to the port can
  read a value or send a false one. Use a network that you trust, such as a VPN.
- The watcher sends one datagram each second. The holder can start later or restart.
- `watch.live` is False when the holder said nothing for `Config.silence` (30 s).
- One watch is one socket and one key. A holder keeps `Config.max_watched` (64) watches.
- A watcher that the holder refused gets `CallError`.
- The rules are in [network](designs.md#network), the bytes in
  [Wire format](wire-format.md#datagrams). `LatestState` is the same without I/O.

## Reconnects

A watch stays open when the connection ends. Nothing needs to be called again.

1. The connection ends. `watch.live` is False, and `watch.value` is still the last value.
2. A `get` or a loop that waits goes on waiting. It raises nothing.
3. Your program connects again, with the [reconnect loop](python.md#connections).
4. rulfo sends each open watch again. The holder answers with the value it has now.
5. `watch.live` is True again. The loop gets that value, also when it did not change.

- A holder that restarted has a new store, and its versions start again at 1. The watcher takes
  its first value, also with a lower version. Compare versions only on one connection, or pass
  your own with `Store.put(key, body, version=...)`.
- `Server.put(key, body, name=...)` takes no version. The versions of a name also start again at
  1 when the server drops its store: the name has no value and no `Peer`. Compare them only on
  one connection. The watcher of rulfo does that (rule 9 of [latest](operations.md#latest)).
- A holder that restarted has no value until its program calls `put` again. A watcher that
  connects before that gets "no value" with `live` True, the same answer as after `remove`.
  On a `Server`, `put` the values of every name before the first `serve`.
- In the watcher, treat "no value" as "keep the current state", unless you mean "stop" with it.
- Each reconnect sends every watched value again. 1000 watches of 1 MiB are 1 GiB for each
  reconnect. Keep values small, and sleep in the reconnect loop.
- Two processes that connect to one `Server` with the same name replace each other. Each turn
  is a reconnect for both.

## Errors

| Exception | Raised by | When | What to do |
|---|---|---|---|
| `rulfo.CallError` | `get`, the loop | The holder refused the watch: it keeps `Config.max_watched` (64) watches for one connection. | Close watches, or raise the limit on the holder. The watch is over: it is not sent again. |
| `rulfo.CallError` | `get`, the loop | The other side holds no values: it has no store, or it is rulfo 0.1.21 or earlier. | Give the other side a store. The watch stays open, and works on a later connection to a side that holds values. |
| `rulfo.CallError` | `get` | `watch.close()` was called. The loop ends without an exception. | Call `watch` again if you need the key. |
| `rulfo.CallError` | `watch` | `Config.max_watches` watches are open. `error.status` is `RF_ERR_FULL`. | Close watches, or raise the limit. |
| `rulfo.PeerClosed` | `watch`, `get`, the loop | `aclose` was called. | Stop using this `Peer` or `Server`. |
| `ValueError` | `put`, `remove`, `watch` | A key that is not 1 to 65 535 bytes of UTF-8, or a value or a store above the limits of the `Store`. | Fix the call. A call that raises changes nothing. |
| `RuntimeError` | `put`, `remove` | This `Peer` or `Server` has no store. | Pass `store=rulfo.Store()`. |
| `RuntimeError` | `put`, `remove` with `name`, `remove_all` | This `Server` has no `name_stores`. | Pass `name_stores=rulfo.NameStores()`. |
| `ValueError` | `put`, `remove` of a `Server` with `name_stores` | A shared key with `name`, or a key by name without `name`. | Pass `name` for a key by name only. |
| `ValueError` | `put` with `name` | `NameStores.max_names` names have a value, or the value is above a limit of the name. | Call `remove_all` for names that will not come back, or raise the limit. |
| `rulfo.ProtocolError` | `serve` of the watcher | A value above the `Config.max_value` of the watcher. `error.status` is `RF_ERR_LENGTH`. | Keep `Store(max_value=...)` of the holder at or below `Config.max_value` of every watcher. The defaults are equal. Until then each reconnect sends the value again and ends the same way. |

A watch that failed keeps its last value in `watch.value`, with `watch.live` False.

## Limits and memory

The limits, with their defaults:

| Setting | Default | What it limits |
|---|---|---|
| `Store(max_keys=...)` | 1024 | Keys that have a value. |
| `Store(max_bytes=...)` | 64 MiB | All keys and values of the store together. |
| `Store(max_value=...)` | 1 MiB | One value. Not above `Config.max_length`. |
| `Config.max_watches` | 64 | Watches this side has open. |
| `Config.max_watched` | 64 | Watches this side keeps for the other party on one connection. |
| `Config.max_value` | 1 MiB | The largest value a watcher accepts. |

A `Server` with `name_stores` has these limits for each name:
[Memory and names that go away](server.md#memory-and-names-that-go-away).

Memory:

- Holder: the store. A removed key keeps nothing.
- Holder, for each connection: at most `send_buffer` bytes and one value wait to be sent. A
  watcher that reads nothing costs that much, for any number of `put`.
- Watcher: one value for each `Watch`, read or not.

What else to know:

- A watcher that does not read delays no other client of a `Server`, and no `put`.
- A value and a reply share one connection. A large value delays the replies and the PINGs
  behind it, and can make a request expire. Keep values small. A reply that waits for room goes
  before the next value.
- A large value on a slow link is not closed as silent: every piece that arrives counts as
  heard. A link that delivers nothing for `Config.silence` seconds is closed, and the value
  starts again from its first byte on the next connection.
- A transport that delivers whole messages, such as a WebSocket, gets a value in messages of
  64 KiB. A link that needs longer than `silence` for one message never delivers the value.
- While a [stream](python.md#replies-as-they-arrive) of the same `Peer` has a full queue, the
  `Peer` reads nothing, so its values wait too. The watch gets the newest value after.
- Versions are for the whole store. A program that passes its own versions cannot use a lower
  one for another key.
- Nobody tells the holder who watches. There is no "last watcher left" event.
- Wildcard keys are [not built](operations.md#not-built).
- Events with no stored value are [designed, not built](designs.md#publish).

## Without asyncio

`rulfo.PeerState` has the same operation without I/O: `watch` and `watch_state` for a watcher,
and a `store` with `send_due` for a holder. See the [API reference](api.md#without-asyncio).
