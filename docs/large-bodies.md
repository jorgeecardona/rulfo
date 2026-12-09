# Large bodies

Use a `Body` when a request body is too large for one frame (`Config.max_length`, 16 MiB), or when
it must not hold up other messages. A `Body` goes in chunks of at most 256 KiB. Other frames go
between the chunks, and after a reconnect the transfer goes on where it stopped.

The rules are in the [chunks model](model.md#chunks). Replies are not sent in chunks: see
[What is not covered](#what-is-not-covered).

## Turn it on

Both sides set `Config.max_bodies` above 0. The default is 0: no chunks.

```python
config = rulfo.Config(max_bodies=2, max_body=512 * 1024 * 1024)
```

| Setting | Default | Meaning |
|---|---|---|
| `max_bodies` | 0 | Bodies in chunks that this side takes at a time. Above 0, it also sends them. |
| `max_body` | 64 MiB | The largest body this side takes. A larger offer is refused. |
| `body_bytes` | 256 MiB | Memory for all the bodies that arrive or wait for their handler. |
| `chunk` | 256 KiB | The most bytes in one chunk that this side sends. |

The receiver reserves room for the whole body when the offer arrives, and gives it back when the
handler ends. An offer that does not fit `body_bytes` is refused as `busy`.

## Send a body

`Body.of` takes bytes in memory. `Body.file` takes a path and reads one chunk at a time, so the
file is never in memory whole.

```python
body = rulfo.Body.file("weights.bin")
result = await peer.request("load", body, timeout=600)
```

`Peer.request`, `Peer.stream`, `Server.request`, `Server.request_one` and `Server.stream` take a
`Body` in place of bytes. The handler gets the whole body in `request.body`, after the last byte
arrived.

The deadline covers the transfer and the handler. Choose a `timeout` that is long enough for both.

This program sends 3 MiB while a small request passes it:

```python
--8<-- "examples/large_body.py"
```

It prints:

```text
ping: pong
checksum: 3145728 bytes, first 0, last 255
too large: busy True
```

## After a cut

The receiver keeps the chunks that arrived. On the next connection the sender offers the body
again, and the receiver says how many bytes it holds. The sender goes on from there. The handler
runs once.

Two cases start again from the first byte: the receiver restarted, and the sender made a new
`Body`. A `Body` has one tag. Make one `Body` for each body, and send the same object again.

A `Body.file` that changes while it is sent fails the call with `BodyChanged`. The size or the
modification time is checked before each chunk.

## When it is refused

| What you get | Why | What to do |
|---|---|---|
| `result.outcome` is `busy` and `result.too_large` | The body is above `max_body` of the other side. | Send it in parts. Do not send it again. |
| `result.outcome` is `busy` | The other side has no room (`body_bytes`, `max_bodies`, `max_running`). | Send it again later. |
| `CallError`, "takes no bodies in chunks" | The other side has `max_bodies` 0. | Set it there, or send bytes. |
| `CallError`, "max_bodies" | This side has `max_bodies` 0. | Set it. |
| `BodyChanged` | The file changed or cannot be read. | Make a new `Body`. |

## What is not covered

- Replies in chunks. A reply is one frame, up to `Config.max_length`. Send a large body to the
  other side as a request. The wire format keeps capability bit 5 for replies.
- A body of unknown length, such as live audio. A `Body` has its size when it is made.
- `Peer.request_copy` and `Server.request_copy`. Two processes cannot share one `Body`: they
  would use two tags and drop each other's chunks. They raise `TypeError`.
- A body that the receiver spills to disk. The handler gets bytes in memory.
