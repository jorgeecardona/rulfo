# Designs, not built

Nothing on this page can be called from Python. Each design has a model with its rules, written
before its code. The models of built code are in [Model](model.md).

| Design | What it would state | State |
|---|---|---|
| [A streamed body](#stream-body) | A body is whole only at its end. The sender keeps a limited window, and a cut fails the body. | Designed. |
| [Quorum](#quorum) | The call says when enough parties completed, when that cannot happen, and what it knows of each. | Designed. |
| [Stored queue](#stored-queue) | A stored message runs at least once. | Designed. |
| [Publish](#publish) | A slow subscriber loses the oldest events and counts them. | Designed. |
| [Several streams in one connection](#streams) | The rules of a request hold when frames of two streams arrive in any order. | Designed. |
| [Newest value over a lossy network](#network) | The receiver ends with the last version when messages are sent again. | Designed. |

## network

!!! warning "Not built"
    There is no code for you to call.

The model is `models/network.py`: the newest value of a key over a connection that loses, reorders
and repeats messages, such as UDP.

### Run it

```bash
uv run python models/network.py
```

```bash
uv run pytest -q tests/test_network_model.py
```

### Rules

- N1. The watcher takes a version only when it is higher than the one it has. It answers each
  message with the version that it has.
- N2. The holder sends its newest version again until the watcher answered with it.
- N3. A version is the number of the holder's start, then the count within that start. A later
  start is newer, whatever the count.

### What it checks

The network is `musil.channels`: any message in flight can arrive next, can be lost, and can arrive
more than once. The holder changes the value 1 or 2 times in each start, and can restart.

| Property | Statement | Fails without |
|---|---|---|
| Never goes back | The watcher's version never gets lower. It says N1 again. | N1 |
| Arrives | After the last restart, the watcher ends with the last version. | N2, N3 |

"Arrives" holds when a message that is sent again and again arrives at some point. On a network
that loses every message nothing arrives.

### What it does not prove

- Real time: how often the holder sends again, and how much traffic that is.
- A network that changes bytes, and anyone who sends false messages.
- Where the number of a start comes from. It must be higher after each restart: a number stored
  on disk, or a clock that never goes back.
- A new connection, more than one key or watcher, and a value above one datagram.

## quorum

!!! warning "Not built"
    There is no code for you to call.

The model is `models/quorum.py`: one task to several parties, done when enough of them completed
it.

### Run it

```bash
uv run python models/quorum.py
```

```bash
uv run pytest -q tests/test_quorum_model.py
```

### Rules

- Q1. Each party gets its own request. All have one deadline.
- Q2. The call ends `reached` when the number needed answered `completed`.
- Q3. The call ends `unreachable` as soon as more parties answered `busy` or `unroutable` than
  can be spared (the parties less the number needed). A refusing party is not asked again.
- Q4. At the deadline, with neither, the call ends `expired`.
- Q5. The outcome does not change. A later answer is dropped.
- Q6. With the outcome the call says of each party `completed`, `refused` or `unknown`. A party
  without an answer is `unknown`: it may have done the task.

A program that no longer needs a party sends it a STOP, which the [request model](model.md#request)
checks.

### What it checks

The model has 3 or 4 parties. Each runs the task or refuses it, and an answer can be lost.

| Property | Statement | Fails without |
|---|---|---|
| Reached is true | After `reached` the number needed completed the task. | Q2 |
| Unreachable is true | After `unreachable` the number needed can never complete it. | Q3 |
| Refused did nothing | A party reported as `refused` did nothing of the task. | Q6 |
| Decided | When every party answered, the call has its outcome. | Q3 |
| Final | What the program got never changes. | Q5 |
| Ends | The call ends, because the deadline passes. | |

The tests also show two states that a program must expect. `unreachable` can follow work: one party
did the task and enough others refused. `expired` can happen although enough parties completed it:
their answers did not arrive.

### What it does not prove

- The STOP, a copy sent again after a reconnect, and two parties under one name, which a call
  must refuse.
- What the program does with the replies of the parties.
- Any code.

## stream body

!!! warning "Not built"
    There is no code for you to call.

The model is `models/stream_body.py`: a body that is still being produced, such as live audio,
sent piece by piece, with text coming back while it is sent.

It has one connection and no resume. Its first use is a recording on one machine: the microphone
cannot wait, and a lost connection means that one of the two programs ended.

### Run it

```bash
uv run python models/stream_body.py
```

```bash
uv run pytest -q tests/test_stream_body_model.py
```

### Rules

- S1. The length is not known. The end of the body is a frame of its own.
- S2. The receiver gives each piece to its program as it arrives. The body is whole only when the
  end arrived.
- S3. The receiver answers each piece with the number of pieces it took, and the end with "done".
- S4. The sender keeps only the pieces that were not taken, at most a window of them. A program
  that produces into a full window fails the body.
- S5. A cut, an overflow and a stop fail the body. A sender that gives up says so when it can.
- S6. The sender takes the body for delivered only on "done".
- S7. The receiver takes pieces also while the sender did not read its text.
- S8. Each side has a deadline.
- S9. The receiver's program starts at the first piece, and can end the request before the body
  ends. The receiver then takes no more pieces, and tells the sender, which stops and never takes
  the body for delivered.
- S10. A stream never resumes. After a cut the body is failed, also when the connection comes
  back.

### What it checks

The model has a body of 1 to 4 pieces, one cut, a connection that comes back, one early end by the
receiver's program, one stop and the deadline of each side.

| Property | Statement | Fails without |
|---|---|---|
| Bounded | The sender keeps at most a window of pieces. | S4 |
| Whole is whole | A body taken for whole has every piece of an ended body. | S2, S10 |
| Done is true | A body that the sender takes for delivered is whole. | S6 |
| Arrives | The whole body arrives when the window holds it, also if the text is never read. | S7 |
| Receiver ends | The receiver's body ends, whole or failed. | S8 |
| Ended takes none | After the program ended the request, no piece is taken. | S9 |

The tests also show that the receiver can have the whole body while the sender takes it for
failed: the answer did not arrive in time.

### What it does not prove

- How fast the pieces are produced and taken: so how large the window must be.
- How much memory the text takes when nobody reads it.
- Two bodies on one connection, bytes and any code.

## stored queue

!!! warning "Not built"
    There is no code for you to call.

The model is `models/stored_queue.py`: a message is stored by the sender and sent again until its
handler ran.

It is at least once: a handler of such a queue must accept the same message again.

### Run it

```bash
uv run python models/stored_queue.py
```

```bash
uv run pytest -q tests/test_stored_queue_model.py
```

### Rules

- U1. A message is queued when the sender has stored it.
- U2. It leaves the store only after the answer `ran`. `busy` does not remove it.
- U3. A message without that answer is sent again, each time as a request with the same id.
- U4. The receiver does not run an id that it remembers.
- U5. The receiver answers `ran` only after the handler finished.

### What it checks

The model has 1 or 2 messages. Connections can be cut, the sender can restart, the receiver can
crash while a handler runs, refuse a message as busy, and forget a finished id.

| Property | Statement | Fails without |
|---|---|---|
| Never lost | A queued message whose handler never finished is in the store. | U2, U5 |
| Runs once | A message runs once, and once more for each time the receiver forgot it at most. | U4 |
| Arrives | Every message runs, when the faults stop. | U3 |

Forgetting is the normal case, not a fault: a [request](model.md#request) keeps an id only until its
deadline and the keep time passed. A message that is sent again later runs again.

### What it does not prove

- Two receivers. With [workers](model.md#work), a message whose answer was lost can go to another
worker
  and run there too.
- Order. A second message can run before the first one.
- A limit of the store, and what happens to a message that fails every time.
- A store that loses what it said it wrote, and any code.

## publish

!!! warning "Not built"
    There is no code for you to call.

The model is `models/publish.py`: events that are not stored, sent to every subscriber.

### Run it

```bash
uv run python models/publish.py
```

```bash
uv run pytest -q tests/test_publish_model.py
```

### Rules

- P1. The publisher never waits for a subscriber.
- P2. Each subscriber has a queue of limited size. A full queue drops its oldest event.
- P3. Events have numbers, one after the other. A subscriber counts what it missed from them.
- P4. No event is sent twice. A queue lasts for one connection.
- P5. On each connection the publisher first says its newest number.

### What it checks

The model has 3 or 4 events and two subscribers. Connections can be cut, and a subscriber can stop
reading.

| Property | Statement | Fails without |
|---|---|---|
| Bounded | The publisher keeps at most a queue of events for each subscriber. | P2 |
| No number twice | A subscriber's program gets no event twice. | P4 |
| Told | When nothing is left to send, each connected subscriber knows of every event, received or missed. | P5 |
| Goes on | Every event is published, also when a subscriber stops reading. | P1 |

### What it does not prove

- A subscriber that never connects again learns nothing of what it missed.
- A publisher that restarts (its numbers start again) and a subscriber that joins late (it would
  count every earlier event as missed). Both need a rule before any code.
- Topics, patterns of topics, memory in bytes, and any code.

## streams

!!! warning "Not built"
    There is no code for you to call.

The model is `models/streams.py`: one request over two ordered streams of one connection, as QUIC
offers them.

### Run it

```bash
uv run python models/streams.py
```

```bash
uv run pytest -q tests/test_streams_model.py
```

### Rules

Today's rules take one ordered stream for granted. With several streams they need these:

- R1. No frame of another stream is read before the CLOCK of the connection.
- R2. All frames of one id in one direction go on one stream: the request and its STOP, the
  replies and the END.

### What it checks

The model has one request with two replies, and both sides read as today. The requester can stop.

| Property | Statement | Fails without |
|---|---|---|
| No protocol error | No connection is closed for a frame before the CLOCK. | R1 |
| Stop holds | No handler starts after the replier read the STOP of its request. | R2 |
| Completes | A request that nobody stops is completed. | R2 |

### What it does not prove

- Cuts and reconnects. A STOP sent on a later connection has no stream of its request there: it
  needs a rule.
- `latest`: an UNWATCH on another stream than its WATCH can arrive first and stop nothing.
- Chunks: DATA before its offer, or an ACK out of order, close the connection today.
- The link check, two requests, and any code.
