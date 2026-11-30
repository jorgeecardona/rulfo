# Operations

This page lists what a program can ask rulfo to do. `request`, the link check, `latest` and
`work` are designed and built. The bytes are in [Wire format](wire-format.md). Designs that you
cannot use yet are under [Designed, not built](#designed-not-built).

## request

A requester sends one request to a key. Every replier that handles the key sends zero, one or
many replies, then an end. The requester gets exactly one outcome, unless it stops waiting
(rule 15).

In the Python package a `Peer` has one remote party, so a request has one replier: the handler
of the key on the other side.

| Outcome | When |
|---|---|
| `completed` | Every replier sent its end, no replier refused, and every reply that was sent arrived. The number of replies can be zero. |
| `busy` | Every replier sent its end, and at least one refused the request. A replier that refused did not run it. |
| `expired` | The deadline passed first. The request may have run. Replies that arrived before the deadline were delivered. |
| `unroutable` | No replier handles the key. Nothing ran. The requester learns this at once, unless the connection drops first: then the outcome can be `expired`. |

With one replier, `busy` means that nothing ran. With more than one, another replier may have run
the request.

Rules:

1. A request has a deadline: a time on the requester's clock. There is no request without one.
2. A request has an id, chosen by the requester. 16 bytes. A replier runs one id at most once.
3. A reply carries the id of its request and its number, from 0. The requester drops a reply for
   an unknown or ended id. From one replier it takes only the next number: it drops a number it
   already has, and a higher one.
4. A replier is not required to reply. It is required to end. A replier that never ends is
   covered by the deadline.
5. An end carries the number of replies the replier sent. The requester accepts the end only when
   it received that many. Otherwise the outcome is `expired` at the deadline.
6. After a reconnect, the requester sends an open request again, with the same id and the same
   deadline, marked as sent again. It does this only for a replier that drops repeated ids.
7. A replier keeps the id of a request it runs until the deadline plus the keep time (a setting,
   60 s by default). It never forgets the id earlier, never while the handler runs, and never to
   make room for another id.
8. A replier drops a copy that it reads after the deadline.
9. A replier looks up the id first, and never runs a copy with a known id. If such a copy is
   marked as sent again, the replier may [send its replies again](#replies-lost-in-a-reconnect).
   Otherwise it answers nothing.
10. A replier refuses a new request that it cannot accept: its store of ids is full, or the
    deadline is longer than the replier accepts (a setting). It sends an end marked busy and does
    not run the handler. A replier that does not drop repeated ids has no store, so only the
    deadline applies. A replier refuses before its first reply.
11. A replier runs or drops a copy marked as sent again. It never answers it with busy or with
    "no handler", because an older copy on the closed connection can still be read and run. It
    refuses another copy only while the connection that brought it is open. If that connection
    ended first, the replier sends nothing and forgets the id: it did not run the request.
12. One connection has at most one copy of a request that has no end. The requester sends a new
    copy after a busy end, or on a new connection. After it sends on a new connection, it reads
    nothing from the old one.
13. A requester may send a refused request again, with the same id and the same deadline, when
    every replier refused it. When only some refused, a retry cannot complete: a replier that
    already ran the request drops the repeat and sends no end.
14. Every process that sends a copy of one request reads the same clock. Two senders may differ by
    at most the keep time minus the handshake limit: 55 s with the defaults. The clock does not
    jump. One process with its own monotonic clock meets this rule. Several processes (several
    API replicas, or a restart that keeps open requests) need a clock they share.
15. A requester may stop waiting for a request. It gets no outcome and no more replies, and it
    does not send that id again. The replier may run the request to its end, unless it reads a
    STOP (rule 17).
16. A requester that sends a copy, when another copy may already have been sent, marks it as
    sent again. Without a connection it waits for one until the deadline: `unroutable` would say
    that nothing ran. It sends such a copy only to a replier that drops repeated ids, as in
    rule 6.
17. A requester that stops waiting (rule 15) may send a STOP with the id to a replier whose
    preface has the stop bit: on the connection it has, or, when it has none that can be used, on
    a later one before the deadline. It sends the STOP only when no other process sends a copy
    of that id, now or later: a process that hands a request over to another one sends no STOP.
    A STOP has no answer.
18. A replier that reads a STOP for an id that it took, and that has no end, cancels the handler.
    From then on it sends no reply and no end for that id, also not again after a copy marked as
    sent again. It keeps the id as rule 7 says. It drops a STOP for an id that it does not know,
    and for one that has ended.

### Stopping a request

A STOP saves work: the handler of a request that nobody waits for is cancelled. It promises
nothing. A requester that stopped waiting cannot learn whether the handler was cancelled.

In the Python package, `Peer.request` and `Peer.stream` send a STOP when the program stops
waiting: see [Cancel](python.md#cancel). `request_copy` sends one only with `stop=True`, because
only the program knows rule 17 there: whether another process sends the same id.

A STOP stops nothing in these cases, and the handler then runs to its end or to its deadline:

- The requester has no connection when it stops waiting, and gets none before the deadline. The
  C core keeps such a request in one of `max_requests` until the STOP is sent. A new request that
  needs the place takes it, and that STOP is never sent.
- The replier has no stop bit: rulfo 0.1.26 and older.
- The connection ends before the replier reads the STOP.
- The replier reads the STOP before the copy. One `rf_peer` reads one connection at a time, so
  this needs a replier that reads a closed connection after a newer one, or a party with several
  connections to one store of ids.
- The party has several processes. The STOP reaches the one that has the connection now.

More limits:

- A STOP frees no place in the store of ids. The id stays until the deadline plus the keep time.
- The replier does not undo what the handler did before the STOP.
- A handler that does not end when it is cancelled keeps its id and its place among the running
  handlers. Its replies and its end are not sent.
- Rule 17 is not checked. A process that sends a STOP for an id that another process waits for
  stops that request: the other process gets `expired`.

### Replies lost in a reconnect

A replier that gets a known id, marked as sent again, tells its program the number of replies sent
and whether the end was sent. The program stores the replies: the C core does not. The
[Python package](python.md) stores them, up to a limit.

The program chooses one of two:

- Send the replies again: all of them, from number 0, in order, up to the newest one. Then send
  the end again, if it was sent. A new reply that was sent before this is dropped by the
  requester, and is part of what is sent again.
- Send nothing. If a reply or the end was lost, the outcome is `expired`.

The program keeps stored replies no longer than the replier keeps the id. It may keep fewer, for
example under a size limit.

A reply that arrives twice reaches the caller once (rule 3). The count in the end stays correct
(rule 5). A refused request has no stored id, so nothing is sent again for it.

### Clocks

A replier reads a deadline on its own clock. It uses the clock value that the requester sends once
on each connection (see [Wire format](wire-format.md#clocks-and-deadlines)). A copy gets the same
deadline however long it waits in a buffer.

That deadline is late by at most the handshake limit. The keep time is longer than the limit, so a
replier still has the id when it reads a copy that is not past its deadline.

Limits:

- rulfo does not check rule 14. Senders that differ by more can make a request run twice.
- With senders that differ, a replier can drop a copy shortly before the real deadline. The copy
  does not run, and the outcome is `expired`.
- A replier that restarts forgets its ids, and can run a copy again. The requester can then get
  replies of both runs in one `completed` outcome. Storing ids on disk is not designed yet.
- Every copy of an id must reach the store that holds it. In the C core a store belongs to one
  `rf_peer`, or is an `rf_ids` that the peers of one party share. In Python,
  [`Server(party_of=...)`](server.md#one-party-with-several-processes) shares it.
- A store stays in its process. Several replier processes behind one address have one store each,
  and a copy that reaches another process runs again.

What a replier that crashed looks like to the requester: no end arrives, and the outcome is
`expired`.

## link check

A side learns that the other side is silent, and closes the connection. The rules are checked in
a [model](model.md#link-check). In the Python package the check is on by default: see
[Peer](python.md#limits-and-waiting). In the C core it is off until `ping_ms` is set.

Both sides send a PING frame (see [Wire format](wire-format.md#kinds)) from time to time. A side
that reads nothing for too long reports the other side as silent. That means one of three things,
and rulfo cannot tell them apart: the network drops the bytes, the other process died, or it did
not run for a long time.

Rules:

1. A side checks a connection only when both prefaces have the link check bit. Otherwise it sends
   no PING and never reports silence on that connection.
2. A side sends a PING as its first frame after its CLOCK, and one more each time its ping time has
   passed (a setting, 10 s by default). A PING carries that ping time.
3. A side keeps a silence count, a time. It starts at zero when the side reads the preface of the
   other side. Every byte that the side reads sets it to zero. What it sends does not. A PING has
   no answer.
4. The limit of a side is its silence time (a setting, 30 s by default), or 3 times the ping time
   in the newest PING it read, whichever is longer.
5. A side whose count is above its limit closes the connection and reports the other side as
   silent.
6. The count grows only while the side runs. The side reads its clock at least once in each step:
   a quarter of its ping time, and at most an eighth of its silence time (2.5 s with the
   defaults). Each time, it adds the time since the last reading, but at most one step. So a pause
   of the side (a suspended machine, a stopped program) adds at most one step.
7. A silent connection ends like any other. Open requests stay open until their deadline and are
   sent again on the next connection (rule 6 of `request`). Kept ids stay kept.
8. The core holds at most one PING that the transport did not take. A side that cannot queue a
   PING tries again later and does not queue a second one.

Limits:

- A side that sends but does not read is not detected. Its requests expire.
- A report comes after the limit of running time, and one step. A side that pauses often reports
  later.
- A side that pauses again and again, and never reads in between, adds one step for each pause.
- A side whose program runs but does not read hears nothing, and closes the connection itself.
- A network that delays bytes for longer than the limit gives a report.
- A side that sends nothing for the silence time less the ping time (20 s with the defaults), for
  example because a handler blocks its event loop, can be reported.
- A transport that delivers whole messages, such as a WebSocket, gives nothing while one message
  is on the way. The Python package sends up to 64 KiB in one message: with the defaults, a link
  slower than about 20 kbit/s can be reported.
- In the Python package, PINGs wait in memory while the transport takes nothing: 32 bytes in each
  ping time, until the connection ends.

## latest

`latest` is checked in a [model](model.md#latest), and a
[test replays the model](model.md#the-replay) on `PeerState` and `Store`. In Python it is `put`,
`remove` and `watch` of `Peer` and `Server`: see the [guide](latest.md).

A holder has a store: for each key at most one value, with a version. A watcher asks for a key and
gets the newest value, now and after each change. Each side of a connection can be a holder, a
watcher or both. The two directions share only the connection.

What a watcher can rely on:

| Statement | When |
|---|---|
| It ends with the newest version | The connection stays up, the watcher reads, and the holder stops changing the key. |
| Versions only go up | On one connection. Also after a reconnect, when the holder kept its store. |
| Its value is marked as not live | From the moment the connection ends until the first value on the next one. |
| Values in between can be skipped | Always. |

Rules:

1. A key is 1 to 65 535 bytes of UTF-8. A watch matches one key exactly.
2. A store gives every change a version: a number higher than every version it gave before, for
   any key. A program may pass its own version when it is higher.
3. A watcher sends a WATCH only to a holder whose preface has the values bit. A watch has an id of
   16 bytes, chosen by the watcher. The watcher uses an id for one watch only.
4. A watch lasts for one connection. On a new connection the watcher sends each open watch again,
   once, with the same id. The holder keeps nothing of a watch after its connection ended.
5. A holder that reads a WATCH marks the watch as due, also when nothing changed. So the watcher
   gets the value of now, or "no value", also when it had the same version before.
6. After a change of the key, the holder marks each watch of it as due. For a due watch it reads
   the store and sends that value in one step, with no wait between the two. It removes the mark
   in that step, or before it. One mark covers any number of changes.
7. The holder sends a VALUE only when the connection has room: its send buffer is below a limit.
   It does not wait for one watcher before it serves another. A change of the store (`put`,
   `remove`) never waits for a watcher.
8. On one watch, a holder sends only a version that is higher than the last one it sent on this
   connection. For a due watch with no higher version it removes the mark and sends nothing.
9. A watcher takes the first VALUE of a watch on a connection whatever its version. After that it
   takes only a higher version, and drops the rest.
10. A watcher keeps one value for each watch: the newest. A side reads nothing from an old
    connection after a new one started. This holds for the watcher and for the holder.
11. When the connection ends, the watcher marks its values as not live. It still gives the last
    value to the program.
12. A removed key is sent as "no value" with a new version. The watch stays, and gets the next
    value of the key. A key that never had a value is sent as "no value" with the highest version
    that the store gave.
13. A holder ends a watch that it does not keep (too many watches, a setting) with a VALUE marked
    refused. It can do this at any time. The watch is over: the watcher keeps its last value,
    marks it as not live and does not send the watch again, on this connection or on a later one.
14. A watcher ends a watch with UNWATCH, when it sent the WATCH on this connection. Otherwise it
    sends nothing. After the end it drops every VALUE of that id.

Rules 8 and 9 say the same thing on the two sides. A watcher is safe with a holder that breaks
rule 8, and a holder that keeps rule 8 is safe for a watcher that breaks rule 9.

Limits:

- A holder that restarts has a new store. The watcher takes its first value, also with a lower
  version (rule 9). A program that needs versions across restarts passes its own versions (rule 2)
  and compares them.
- Two holder processes do not share a store. A watcher that moves between them can see an older
  value. Two processes that connect to a `Server` with one name replace each other, and each turn
  is such a move.
- Versions are for the whole store (rule 2). A program that passes its own versions cannot use a
  lower one for another key.
- A reconnect sends every watch and every value again. 1000 watches of 1 MiB are 1 GiB for each
  reconnect. Rule 7 limits the memory, not the traffic.
- A value that is still on the way when the connection ends starts again from its first byte.
- A value and a reply share the send buffer. A large value delays every other frame of the
  connection, PINGs included, and can make a request expire. Keep values small.
- A watcher whose process does not read gets nothing. With the [link check](#link-check) its
  connection ends, and after a reconnect it gets the value of that moment.
- "Live" says that the value came on this connection. It does not say that the holder has no newer
  one.
- A peer without the values bit gets no WATCH: a `Peer` or `Server` without a store, and rulfo
  0.1.21 and older. The watch stays open and is never live on that connection. `Watch.get`
  raises `CallError`.
- Nobody tells the program who watches. There is no "last watcher left" event.

## work

A program gives one task to one of several workers. `work` is a call on top of
[`request`](#request): no frame of its own, and nothing that a worker has to add.

In the Python package it is `Server.request_one`: see
[One task for one of several workers](server.md#one-task-for-one-of-several-workers).

Rules:

1. A task is one request with one id and one deadline. It is offered to one worker at a time, in
   the order that the caller gives, starting after the worker of the last offer.
2. The next worker is tried only after `busy` or `unroutable`: the worker before it did not run
   the task. A worker without a connection is passed over.
3. After `completed` or `expired` nothing more is tried. After `expired` the task may have run.
4. When no worker took the task, the outcome is `busy` if one of them refused it as busy, and
   `unroutable` otherwise.

So a task runs at most once. [The model](model.md#work) checks it.

Limits:

- rulfo does not check that a refusal is true. A handler that says busy says that it did nothing:
  one that does a part of the task first lets the next worker do it again.
- No task is kept after its deadline, and no worker asks for one. There is no queue.
- No task runs "at least once". After `expired` the caller decides what to do.
- A refusal that is lost with its connection ends the call `expired`, although nothing ran.
- A worker that takes no more bytes keeps the call waiting: the next one is not tried.

## Planned and not planned

`request`, the link check, `latest` and `work` are built. A rule is written and checked in a
model before its code.

| Need | Covered by | What it states |
|---|---|---|
| Request and reply, a query, a batch with an acknowledgement | `request`, built | One of the four outcomes. |
| The newest value of a key, state pushed to many parties | [`latest`](#latest), built | A watcher that stays connected ends with the newest version of each key. On one connection versions never go back. Values in between can be skipped. Memory is one value for each key. |
| Learn that the other side is gone | a link check (PING), built | "Gone" is reported only after the connection ended, or stayed silent for longer than a limit. |
| Stop work that nobody waits for | [STOP](#stopping-a-request) of `request`, built | A replier that reads the STOP cancels the handler and sends nothing more. A STOP can be lost: nothing says that it arrived. |
| Who is connected | [`presence_key`](server.md#who-is-connected) of `Server`, built | A `latest` value with the names that have a connection. |
| A task for one of several workers (PUSH/PULL) | [`work`](#work), built | A task runs on at most one worker. It is not queued and not kept after its deadline. |

The shape that `latest` and the link check keep:

- One wire protocol. Each addition has its own capability bit.
- One connection between two parties. Each side holds its own values: there is no broker and no
  second hop.
- A slow watcher gets fewer values in between. There is no queue for each watcher.

## Designed, not built

Each design has a model with its rules. None of them is in the Python package.

| Design | What it would state | State |
|---|---|---|
| [A request body in chunks](model.md#chunks) | A large body goes on after a reconnect and is given once. | In the C core, off by default. Replies are not sent in chunks yet. |
| [A streamed body](model.md#stream-body) | A body is whole only at its end. The sender keeps a limited window, and a cut fails the body. | Model only. |
| [Quorum](model.md#quorum) | The call says when enough parties completed, when that cannot happen, and what it knows of each. | Model only. |
| [Stored queue](model.md#stored-queue) | A stored message runs at least once. | Model only. |
| [Publish](model.md#publish) | A slow subscriber loses the oldest events and counts them. The last events can be lost without a count. | Model only. |
| [Several streams in one connection](model.md#streams) | The rules of a request hold when frames of two streams arrive in any order. | Model only. |
| [Newest value over a lossy network](model.md#network) | The receiver ends with the last version when messages are sent again. | Model only. |

## Not built

Nothing is designed for these:

- Brokers, proxies, routing between machines and wildcard keys.
- Compatibility with ZeroMQ or Zenoh.

## Out of scope

- Discovery. The address of the peer is given.
- Encryption. The transport does it (socket permissions, TLS).
- Storage. The host program saves and loads. The core only says what to save.
