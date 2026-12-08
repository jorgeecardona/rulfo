# Errors

Find the exception you got in the first table, and do what its row says. An outcome such as
`busy` or `expired` is not an exception: `request` returns it. See [Peer](python.md#send-a-request).

Every exception of rulfo is a subclass of `rulfo.RulfoError`.

## Exceptions that rulfo raises

| Exception | Raised by | When | What to do |
|---|---|---|---|
| `rulfo.PeerClosed` | `request`, `request_copy`, `request_one`, `stream` and the loop over a `Stream`, `wait_connected`, `serve`, `watch`, `Watch.get`, the loop over a `Watch` | `aclose` was called. A request or a watch that was open at that time fails with it too. | Stop using this `Peer` or `Server`. End the reconnect loop. |
| `rulfo.ProtocolError` | `serve` | The other side sent bytes that are not rulfo, or the handshake took longer than `Config.handshake`. | Connect again after a wait. `error.status` names the cause. If it repeats, the other side is not rulfo, or the two sides differ in `max_length`. |
| `rulfo.Silent` | `serve` | Nothing arrived for longer than the silence limit: the network drops the bytes, the other side died, or it did not run for that long. | Connect again after a wait. Open requests stay open until their deadline. It is a `ProtocolError`, so catch it first. |
| `rulfo.Overloaded` | `serve` | The other side reads too little of what this side sends. | Connect again after a wait. |
| `OSError` and others | `serve` | The transport raised it: a connection that broke, for example. | Connect again after a wait. |
| `rulfo.NotCompleted` | `Result.one()` | The outcome is not `completed`. | Read `error.result.outcome`. |
| `rulfo.RemoteError` | `Result.one()` | The reply is an error reply: the handler on the other side raised an exception. | The message is the type and the text of that exception. |
| `ValueError` | `Result.one()` | The request completed with no reply, or with more than one. | Read `result.replies`. |
| `rulfo.StreamStalled` | the loop over a `Stream` | The queue was full and the program did not keep up: see [Peer](python.md#replies-as-they-arrive). The request was dropped. | Take replies faster, or do slow work outside the loop. Send it as a new request only if it may run twice. |
| `RuntimeError` | the loop over a `Stream` | The `async with` block of the stream has ended. | Read the replies inside the block. |
| `rulfo.CallError` | `request_copy` | The call is not valid now. | Read `error.status`. `RF_ERR_STATE`: this `Peer` already waits for this id, or `sent_before` is true and the other side does not drop repeated ids. |
| `rulfo.CallError` | `watch`, `Watch.get`, the loop over a `Watch` | The watch cannot give a value: refused, closed, too many, or the other side holds no values. | See the table in [Latest value](latest.md#errors). |
| `RuntimeError` | `put`, `remove` | This `Peer` or `Server` has no store. | Pass `store=rulfo.Store()`. |
| `ValueError` | `request`, `request_copy` | An empty key, a timeout that is not above 0, a key plus body above `max_length`, an id that is not 16 bytes. | Fix the call. |
| `TypeError` | `request`, `request_copy`, `Request.reply` | The body is a `str`. | Pass bytes: `text.encode()`. |
| `ValueError` | `Request.reply` | A body above `max_length`. | Send smaller replies. |
| `RuntimeError` | `Request.reply` | The handler of this request has finished. | Call `reply` only while the handler runs. |

`Silent` needs the [link check](operations.md#link-check) on both sides. It is on by default.
rulfo 0.1.14 and earlier do not have it: with such a side, a silent connection raises nothing.

Three status names of `ProtocolError`, from real runs:

- `RF_ERR_MAGIC`: the first bytes are not rulfo. A text protocol on the same port, for example.
- `RF_ERR_HANDSHAKE`: the other side sent nothing in time.
- `RF_ERR_LENGTH`: a key plus body above the `max_length` of the side that receives it, or a
  watched value above its `Config.max_value`.

The reconnect loop in [Peer](python.md#connections) catches the three rows that say "connect
again".

## Exceptions that your handler raises

| The handler raises | The requester gets | rulfo logs it |
|---|---|---|
| `rulfo.Busy` before its first reply | the outcome `busy` | No |
| `rulfo.Busy` after a reply | an error reply, then `completed` | Yes |
| any other `Exception` | an error reply, then `completed` | Yes |
| nothing: it still runs at the deadline, and is cancelled | the outcome `expired` | No |
| nothing: the requester stopped waiting, and it is cancelled | nothing: it does not wait | No |

- An error reply has `error=True`, and its body is `TypeName: message`. The text of your
  exception goes to the other side: catch exceptions whose text must stay private.
- The log is on the logger named `rulfo`, at level `ERROR`, with the traceback.
- `completed` does not mean that the handler succeeded. Check `reply.error` for each reply, or
  call `result.one()`, which raises `RemoteError` for an error reply.

`examples/outcomes.py` in [Peer](python.md#answer-requests) runs each row but the second, and
shows the output.
