# Large bodies

Use a `Body` when a request body is too large for one frame (`Config.max_length`, 16 MiB), or when
it must not hold up other messages. A `Body` goes in chunks of at most 256 KiB. Other frames go
between the chunks, and after a reconnect the transfer goes on where it stopped.

The rules are in the [chunks model](model.md#chunks) and the
[stream body model](model.md#stream-body). Replies are not sent in chunks: see
[What is not covered](#what-is-not-covered). For a body whose length is not known, such as live
audio, see [A body of unknown length](#a-body-of-unknown-length).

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

## A body of unknown length

Use `Peer.open` for a body that is still being produced, such as live audio. The handler starts
at the first piece and reads the pieces as they arrive. Text goes back while you write.

```python
--8<-- "examples/stream_body.py"
```

The streamed example prints:

```text
heard 1 s
heard 2 s
heard 3 s
done after 96000 bytes
```

Both sides set `Config.max_bodies` above 0. The deadline covers the whole body: choose `timeout`
for the longest recording, and raise `Config.max_deadline` on both sides above an hour.

On the sender:

| Call | What it does |
|---|---|
| `await call.write(piece)` | Adds bytes. It waits while this side holds more than `Config.stream_buffer`. |
| `call.write_nowait(piece)` | Adds bytes, or fails the body with `BodyOverflow`. It never waits. |
| `await call.end()` | Ends the body. The end goes after the bytes written. |
| `call.replies` | The replies of the handler, as they arrive. |
| `await call.result()` | The outcome. Wait for it inside the block. |

A microphone cannot wait: use `write_nowait`. A body with a gap is worse than a failed body.

On the handler, `async for piece in request.pieces()` gives each piece. A piece is acknowledged
when the loop takes it, so a handler that reads slowly makes the sender wait. The sender holds at
most 1 MiB in flight, and `stream_buffer` more.

### A cut, and a retry

A stream is never sent again and never resumes. When the connection ends:

| Side | What happens |
|---|---|
| Sender | `write`, `end` and `result` raise `BodyCut`. `started` is true when the handler ran, and `None` when it may or may not have run. |
| Handler | The loop of `pieces()` raises `BodyFailed`. The handler can keep what it read. Its replies are dropped. |

Leaving the block without the outcome gives up: the other side is told to stop, and its handler is
cancelled. A handler that ends the request early makes `write` raise `BodyEnded`, with the
outcome in `result`.

Retry a stream only when it is safe. `busy` and `unroutable` mean the handler did not run, and
`BodyCut` with `started` true means it did. When `started` is `None`, put a session id in the
first piece, so that the handler can drop a second copy.

### From C

The C core does the same without Python. `examples/stream_poll.c` sends a body over a unix
socket with `poll()`, holds only the bytes that the other side did not take, and reads text while
it sends. Build and run it as its first lines say.

```c
--8<-- "examples/stream_poll.c"
```

The C program prints:

```text
reply: 16000 bytes
reply: 32000 bytes
reply: 48000 bytes
reply: 64000 bytes
reply: total 64000
outcome: completed
```

The calls, in order: `rf_request_chunked` with `RF_TOTAL_UNKNOWN`, then at each `RF_EV_BODY_ACK`
drop the bytes below `number` and call `rf_body_next` until `RF_BODY_WAIT`, then `rf_body_end`.
The header of `core/include/rulfo.h` has the rules.

## What is not covered

- Replies in chunks. A reply is one frame, up to `Config.max_length`. Send a large body to the
  other side as a request. The wire format keeps capability bit 5 for replies.
- A stream that goes on after a cut. A cut fails it.
- A deadline for the time between pieces. The deadline is one for the whole request.
- `Peer.request_copy` and `Server.request_copy` with a `Body` or a stream. Two processes cannot
  share one body. `Body` raises `TypeError`.
- `Server.open`. Use `Peer.open`.
- A body that the receiver spills to disk. The handler gets bytes in memory.
