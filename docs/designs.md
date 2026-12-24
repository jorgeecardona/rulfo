# Designs, not built

Nothing on this page can be called from Python. Each design has a model with its rules, written
before its code. The models of built code are in [Model](model.md).

| Design | What it would state | State |
|---|---|---|
| [Stored queue](#stored-queue) | A stored message runs at least once. | Designed. |
| [Publish](#publish) | A slow subscriber loses the oldest events and counts them. | Designed. |
| [Several streams in one connection](#streams) | The rules of a request hold when frames of two streams arrive in any order. | Designed. |
| [Newest value over a lossy network](#network) | The receiver ends with the last version when messages are sent again. | Designed. |

## network

!!! note "Built"
    `udp_hold` and `udp_watch` follow these rules: see the [guide](latest.md#over-udp).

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
- N4. Each answer carries the watcher's session: a number that is higher after each restart of the
  watcher. The holder keeps the answers of the newest session it has heard from, and drops an
  answer of an older one.
- N5. The watcher sends its answer again and again, also when it has no value yet. A lost answer
  and a restart are then noticed without any other message.
- N6. The number of the holder's start is higher after each restart: a clock that never goes back,
  not a count that starts again. A holder that reads a WATCH with a start above its own takes that
  start plus 1 as its own, because its clock went back.
- N7. The holder sends one VALUE for each WATCH that is behind its newest version, and one when
  the value changes. After a WATCH whose body names the holder's current start, which proves that
  the address reads the holder's datagrams, it also sends again after 50 ms, doubling up to 1 s,
  while the answer is behind, at most 8 times. A WATCH that is up to date gets a VALUE marked
  current, with no key and no body. A watch that sent nothing for `silence` is forgotten.
- N8. The watcher sends its WATCH every `refresh` (1 s), also with no value. A watch is live while
  the holder sent a VALUE for it within `silence`.

The bytes are in [Wire format](wire-format.md#datagrams). A datagram has at most 1152 bytes of key
and body. N7 and N8 are about time: the model does not check them.

### What it checks

The network is `musil.channels`: any message in flight can arrive next, can be lost, and can arrive
more than once. The holder changes the value once or twice in each start, and can restart. The
watcher can restart too, and then has no value.

| Property | Statement | Fails without |
|---|---|---|
| Never goes back | The watcher's version never gets lower. It says N1 again. | N1 |
| Versions are new | The holder never makes a version that it made before. | N6 |
| Arrives | After the last restart of either side, the watcher ends with the last version. | N2, N3, N4, N5 |

"Arrives" holds when a message that is sent again and again arrives at some point. On a network
that loses every message nothing arrives.

### What it does not prove

- Real time (N7, N8): the times, and how much traffic they make. There is no congestion control.
- The rule of N6 for a clock that went back, and the cap of 8 resends in N7. Tests of the code
  check both, and the times of N7 and N8.
- A network that changes bytes, and anyone who sends false messages.
- Where the number of a start comes from (N6). `udp_hold` takes the wall clock in microseconds.
- More than one key or watcher, and a value above one datagram.
- How often the watcher repeats its answer, and how much traffic that is.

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
