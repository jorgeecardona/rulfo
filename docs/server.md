# Server

Use `rulfo.Server` when many clients connect to one process. It keeps one `Peer` for each
client, found by a name. Your program accepts each connection, finds out who is calling, and
passes the connection to `serve` with that name.

The blocks on this page are parts of
[`examples/auth_server.py`](https://gitlab.com/cardona-oss/rulfo/-/blob/main/examples/auth_server.py).
[Run the example](#run-the-example) has the commands and the output.

## Check who is calling

rulfo has no authentication. Whoever gives a name gets the requests you send to that name, so
check the name before `serve`.

In the example, the first line of a connection is `name token`. `check_caller` reads that line
from the same reader that rulfo uses afterwards, so rulfo starts at the next byte:

```python
--8<-- "examples/auth_server.py:check"
```

- `check_caller` has a time limit. Without one, a client that sends nothing holds a connection
  open.
- `hmac.compare_digest` compares the token in a time that does not depend on where it differs.
- `Request.caller` is the name you passed to `serve`. A handler reads it to know who asks.
- The `Peer` of a name stays across reconnects, so a request that is sent again does not run
  twice.
- A second connection with the same name replaces the first. The first call of `serve` returns.

## Send a request to a client

`server.request` takes the name first:

```python
--8<-- "examples/auth_server.py:request"
```

- `server.connected` is a tuple of the names a request can be sent to now, sorted.
- A name with no connection gives `unroutable`, as `worker-9` here.
- A name whose connection is in the handshake makes the call wait.

## TLS

rulfo does not encrypt. Give `asyncio.start_server` an `ssl.SSLContext`, and `StreamTransport`
works on the encrypted stream with no other change:

```python
--8<-- "examples/auth_server.py:tls"
```

The server passes it as `asyncio.start_server(accept, "127.0.0.1", PORT, ssl=tls_context())`.
The client passes its own context to `asyncio.open_connection(..., ssl=...)`: see `tls_context`
in `examples/worker.py` below.

To try it with a certificate that you sign yourself:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost \
  -addext subjectAltName=IP:127.0.0.1 -keyout server.key -out server.crt
RULFO_CERT=server.crt RULFO_KEY=server.key python examples/auth_server.py
RULFO_CA=server.crt python examples/worker.py worker-1 token-1
RULFO_CA=server.crt python examples/worker.py worker-2 token-2
```

The output is the same as without TLS. Each command needs its own terminal.

## Memory for each client

`config` applies to every `Peer` of the server. Its limits count for each client, not in total:
with the defaults, each client can have 64 handlers running and 16 MiB of stored replies.

A `Peer` allocates memory for `max_ids` ids when it is made. Measured on Linux x86_64:

| `max_ids` | Memory for each client |
|---|---|
| 4096 (default) | about 290 KB |
| 256 | about 28 KB |

A server with a store adds 2 KB for each client: 32 bytes for each of `max_watched` (64).

```python
--8<-- "examples/auth_server.py:config"
```

`max_ids` also limits the rate of new requests from one client: see
[Limits and waiting](python.md#limits-and-waiting).

The server drops the `Peer` of a name that has no connection, no open request, no open
`Watch` of the server, no running handler and no kept id. It looks for them each time a
connection arrives. A name keeps its ids for `keep` (60 s) after the deadline of its last request.

## Shut down

Stop in this order:

```python
--8<-- "examples/auth_server.py:shutdown"
```

1. `listener.close()` stops new connections.
2. `server.aclose()` closes every connection, fails the open requests with `PeerClosed` and
   cancels the handlers. Every call of `serve` returns.
3. `listener.wait_closed()` waits until every call of `accept` returned. Before step 2 it waits
   until every client goes away.

After `aclose`, `request`, `request_copy`, `request_one`, `stream`, `watch` and `serve` raise
`PeerClosed`. If the call of `aclose` is cancelled, call it again.

`aclose` closes every connection and cancels every handler before it waits. A handler that is slow
to stop delays the return of `aclose`, and no other client.

Nothing waits for the handlers to finish their work. A requester keeps a request that was
running open. It ends `expired` at its deadline, or it runs again on a server that the requester
reaches before then, as in the
[Quickstart](quickstart.md#stop-the-server-during-a-request).

## Who is connected

In the server process, read `server.connected`. To let a client see it, give the server a
`presence_key`: the server keeps the names that have a connection under that key, and a client
[watches](latest.md) it.

```python
--8<-- "examples/presence.py"
```

The presence example prints:

```text
['dashboard']
['dashboard', 'worker-1']
['dashboard']
```

- The value is a JSON list of the names, sorted. A name is in it while a request can be sent to it.
- A client that stops without closing its connection leaves the list when the
  [link check](operations.md#link-check) closes it: after about 30 s with the defaults.
- As with every watched value, a watcher that is slow can miss a change in between. It gets the
  list of the moment.
- While a second connection replaces the first of a name, the list can be without it for a moment.
- Every client that can watch sees every name. Do not set a `presence_key` when names are secret.
- The key is a normal key of the server's store. Do not `put` it yourself.
- The store can refuse the list: it is longer than `max_value` (1 MiB, or `max_length` when that
  is smaller), or the other values filled `max_bytes`. The server logs an error, keeps the
  earlier value and writes the list again at the next connect or disconnect.

## A value for one name

Use `name_stores` when each name has its own value for a key, and no name may read the value
of another one: a desired state, a certificate, a secret.

```python
--8<-- "examples/name_values.py:holder"
```

- `put(key, body, name=...)` sets the value for one name. `remove(key, name=...)` removes it.
- The name is the one that you pass to `serve`.
- The name does not need a connection. The name gets it when it connects.
- All names use the same key. Do not put the name in the key.
- Call `put`, `remove` and `remove_all` from the event loop of the `Server`. From another
  thread use `loop.call_soon_threadsafe(lambda: server.put(key, body, name=name))`.

Each name watches the key as on the [Latest value](latest.md) page:

```python
--8<-- "examples/name_values.py:watcher"
```

The name values example prints:

```text
node-1: b'containers of node-1'
node-2: b'containers of node-2'
node-1 asks for the certificate: None
node-1: no value
names with values: ('node-2',)
```

How a key is read:

- A watch reads the store of the name of its connection. No key reaches the store of another
  name.
- Every key is by name, with two exceptions: the `presence_key`, and the keys that you list in
  `NameStores(shared_keys=...)`. Every name reads those from one shared store, and `put`
  takes them without `name`.
- The `presence_key` is a shared key that the server writes. rulfo does not refuse
  `server.put(presence_key, ...)` or `server.remove(presence_key)` without `name`: your program
  can write the list that every name reads. Do not call them.
- A key is shared or by name, never both. `put` with `name` raises `ValueError` for a shared
  key. `put` without `name` raises `ValueError` for a key by name.
- The split cannot change while the `Server` runs. Each store has its own versions, and a
  watcher drops a lower version. A watch that moved to another store could lose a value.
- Each name has its own versions: 1, 2, 3 and so on. `put` with `name` takes no version.
- The versions of a name start again at 1 after a restart, and when its store is dropped: the
  name has no value and no `Peer`. Compare versions only on one connection. The watcher of
  rulfo does that (rule 9 of [latest](operations.md#latest)).
- There is no counter for the whole server. It would show one name how often the values of the
  other names change.
- A new connection with the same name gets the values of the name.
- Names that are one party with `party_of` do not share their values.

### What is protected

A connection with the name `node-1` cannot learn from rulfo:

- A value of another name.
- Whether another name has a value for a key. The answer is "no value" with the version of its
  own store, as for a key that nobody has.
- How often the values of another name change. A `put` for `node-2` sends nothing to `node-1`,
  and it does not change the versions that `node-1` sees.

rulfo never refuses a watch for these keys, so there is no "refused" answer to compare.

What is not protected:

- The name. rulfo does not check it. A connection that you pass to `serve` as `node-1` reads
  every value of `node-1`. Check the name first: see [Check who is calling](#check-who-is-calling).
- The spelling of a name. rulfo compares names byte for byte: `A` and `a`, `a ` and `a`, and
  `é` in NFC and in NFD are separate names with separate stores. Normalise a name once, before
  `serve` and before `put`.
- The bytes on the network. Use [TLS](#tls).
- The shared keys and the `presence_key`. Every name reads them, and the presence list has
  every name in it.
- Time. All names share one event loop, so a name can measure that the server is busy.
- The server process. Your program reads every value, and rulfo keeps them in memory as they
  are.

### Memory and names that go away

| Setting | Default | What it limits |
|---|---|---|
| `NameStores(max_names=...)` | 1024 | Names that have a value, connected or not. |
| `NameStores(max_keys=...)` | 16 | Keys of one name that have a value. |
| `NameStores(max_bytes=...)` | 1 MiB | All keys and values of one name together. |
| `NameStores(max_value=...)` | 1 MiB | One value. Not above `Config.max_length`. |

- The stores by name hold at most `max_names` times `max_bytes`: 1 GiB with the defaults.
- The server uses more than that: one value that is being sent for each connection, the
  shared store that `presence_key` or `shared_keys` makes (64 MiB by default), and one empty
  store for each connected name without a value. For the memory of each `Peer`, see
  [Memory for each client](#memory-for-each-client).
- A `put` above a limit raises `ValueError` and changes nothing.
- A value stays until you remove it, also when the name has no connection.
- Call `server.remove_all(name)` for a name that will not come back. It removes every value of
  the name and returns how many there were.
- `server.names_with_values` is a tuple of the names that have a value, sorted.
- A store with no value takes no memory after the `Peer` of its name is dropped.
- Nothing is written to disk. After a restart, `put` the values of every name before the first
  `serve`. The versions start at 1.
- A name that connects before its `put` gets "no value". That is the same answer as after
  `remove`, and it is live.
- In the watcher, treat "no value" as "keep the current state", unless you mean "stop" with
  it. A watcher that stops its work on "no value" stops it after each restart of the server,
  until the `put`.

## One task for one of several workers

`server.request_one` takes a list of names and gives the task to one of them: a worker that is
busy or does not handle the key passes it on to the next.

```python
--8<-- "examples/work.py"
```

The work example prints:

```text
completed worker-1 resized a.png
completed worker-3 resized b.png
completed worker-1 resized c.png
busy
```

- The task runs on at most one worker. The rules are in [work](operations.md#work).
- The workers take turns, and each key has its own turn. `worker-2` refuses here, so `b.png` goes
  on to `worker-3`.
- `timeout` is one time for all offers together.
- `expired` ends the call: the worker may have run the task, so no other one gets it.
- A handler refuses with `raise rulfo.Busy` before it does any work. A handler that reaches
  `max_running` of its `Peer` refuses by itself.
- `server.request_one(server.connected, ...)` offers the task to every party that is connected.
- Nothing is queued. When every worker is busy, the outcome is `busy`, and your program decides
  when to try again.

## One party with several processes

Give `party_of` when several processes of one client connect at the same time, each with its own
name, and one of them may send a request again that another one sent. This fragment needs your
handlers:

```python
def party_of(name: str) -> str:
    return name.rsplit("-", 1)[0]  # "api-1" and "api-2" are the party "api"


server = rulfo.Server(handlers=handlers, party_of=party_of)
```

- Names with one result share the ids they sent. A request that `api-2` sends again with the id
  of `api-1` does not run twice.
- The answer goes to the name that sent the newest copy: the stored replies, the later ones and
  the end.
- `request_copy(..., stop=True)` from that name cancels the handler.
- Every process of a party can read the stored replies of its requests and stop them. Give two
  names one result only when that is right, and check the names.
- `max_ids` and `replay_bytes` count for the party. `max_running` counts for each name.
- The ids of a party take about 280 KB of memory once, and each name about 11 KB more.
- The `Peer` of a name is kept while it got the newest copy of an id that is kept, as without
  `party_of`.
- `party_of` must give the same result for a name every time. It can be called before the name
  connects.
- Several server processes share nothing: all names of a party must reach one of them.

## What Server does not have

- No listener. Your program calls `asyncio.start_server` or its web framework.
- No authentication and no encryption. See the two sections above.
- No rule for who may watch which key of one store. For values that only one client may read,
  use [A value for one name](#a-value-for-one-name).
- No call that waits for a name to connect. Look at `server.connected`, as the example does.
  `request_copy` with `sent_before=True` waits for the name: see
  [A second process takes over](python.md#a-second-process-takes-over).
- No callback when a client connects or disconnects. Your `accept` function knows both: it
  runs before `serve` and after `serve` returns.
- No request to all clients. Loop over `server.connected` and call `request` for each name.
  For state that every client needs, `put` a value that the clients watch: see
  [Latest value](latest.md).
- No list of the names that are away. `connected` has only the names with a connection. A
  silent client whose connection closes leaves `connected`; a request to that name returns
  `unroutable` until it connects again.
- No limit on the number of clients. Count them in `accept` if you need one.
- No state outside the process. Two server processes do not share clients or ids.

## Run the example

`examples/worker.py` is the client. It sends its name and token, answers `resize`, and sends
one request to the server:

```python
--8<-- "examples/worker.py"
```

1. Start the server in terminal 1. It waits for two workers:

    ```bash
    python examples/auth_server.py
    ```

2. Try a wrong token in terminal 2:

    ```bash
    python examples/worker.py worker-1 wrong
    ```

3. Start the first worker in terminal 2:

    ```bash
    python examples/worker.py worker-1 token-1
    ```

4. Start the second worker in terminal 3:

    ```bash
    python examples/worker.py worker-2 token-2
    ```

The worker with the wrong token prints:

```text
[worker-1] the server refused the connection
```

The server prints, and then stops:

```text
[server] listening on port 7374
[server] refused a connection
[server] worker-1 passed the check
[server] worker-2 passed the check
[server] worker-1: completed b'worker-1 resized to 640x480'
[server] worker-2: completed b'worker-2 resized to 640x480'
[server] worker-9: unroutable
[server] stopped
```

Then worker-1 prints:

```text
[worker-1] who: b'you are worker-1'
[worker-1] the server closed the connection
```
