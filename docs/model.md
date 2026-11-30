# Model

This page says what each model proves and what it does not. The models are in `models/`, written
with [musil](https://pypi.org/project/musil/). The rules they check are in
[Operations](operations.md). The [chunks](#chunks) and [network](#network) models are designs,
with their rules on this page. The C core does what [chunks](#chunks) describes, the Python
package does not yet. Nothing does what [network](#network) describes. [quorum](#quorum) is a
design too, with its rules on this page, and nothing does it yet. So is
[stream body](#stream-body), [stored queue](#stored-queue), [publish](#publish) and [streams](#streams).

## request

### Run it

```bash
uv run python models/request_reply.py
```

```bash
uv run pytest -q
```

### What it checks

The model has one request, 0 to 2 repliers and a deadline. Its faults are a handler that never
ends, one replier crash, one connection drop (up to 2 in the tests) and refusals (1 by default).

A drop loses every frame toward the requester. The replier can still read the request copy of the
closed connection, at any later time. After a `busy` outcome, the requester can retry once.

After a copy sent again with a known id, the program sends its replies again or does nothing.

On the replier's side the deadline passes for each connection on its own, at any time: before or
after the requester's deadline, and before or after the one of another connection.

Three more actions are off by default and on in their tests:

- A takeover (rule 16), up to 2 in the tests. The requester process is gone, with its connections
  and with what it received. A new process has the request and no connection. When it gets a
  connection to a replier, it sends a copy on it. The outcome is the one that the new process
  gets.
- A first send without a connection. The requester sends no copy, and the outcome is
  `unroutable`.
- A requester that stops waiting (rule 15). It gets no outcome. It sends a STOP to each replier
  that it has a connection to (rule 17). A STOP is a frame like a copy: a drop loses it or leaves
  it readable on the closed connection, and the replier reads it in the order it was sent. A
  replier that reads it cancels the handler (rule 18). After it the requester sends nothing.

| Property | Holds with | Fails without it |
|---|---|---|
| Every request gets an outcome, also after a retry | the deadline | one hung handler, one crash, one lost frame or a partly refused retry leaves it open |
| A replier runs one id at most once | repeats sent only to a replier that drops repeated ids | a repeat runs the handler again |
| A replier runs one id at most once | the id is kept until every deadline passed | an id forgotten while the handler runs, or when it is done, runs again |
| A replier runs one id at most once | the id is kept until every deadline passed | kept only until the deadline of the copy that ran, a late copy of another connection runs again |
| A replier runs one id at most once | a takeover copy sent only to a replier that drops repeated ids (rule 16) | the copy runs the handler again |
| A replier runs one id at most once | a retry only when every replier refused | a retry to a replier that ran it, and does not drop repeats, runs it again |
| In a `busy` outcome, a replier that refused did not run it | one copy without an end per connection | a second copy runs while the busy end is delivered |
| In a `busy` outcome, a replier that refused did not run it | a copy sent again is never refused | the old copy is read late and runs |
| In a `busy` outcome, a replier that refused did not run it | the requester stops reading the old connection | an old busy end arrives while the new copy runs |
| In a `busy` outcome, a replier that refused did not run it | a refusal is sent only on the connection that brought the copy | the busy end answers a copy sent again, which then runs |
| In a `busy` outcome, a replier that refused did not run it | a process that takes over marks its copy as sent again (rule 16) | the copy is refused, and the copy of the first process is read late and runs |
| After `unroutable`, no replier ran the request, and none runs it later | a process that takes over waits for a connection (rule 16) | it answers `unroutable` after the copy of the first process ran |
| `completed` means every reply arrived | the reply count in the end | a reply lost in a connection drop goes unseen |
| No reply reaches the caller twice | the requester takes only the next reply number | a reply sent again is counted twice |
| No reply reaches the caller after the outcome | late replies are dropped | a reply in flight at the deadline is delivered |
| With no replier connected at the first send the outcome is `unroutable`, and never `expired` | the requester detects that there is no replier | the request waits and ends `expired` |
| A requester that stopped waiting gets no outcome and takes no frame | it drops every frame of the id (rule 15) | a frame in flight gives it an outcome |
| A replier runs one id at most once | a STOP leaves the id in the store (rule 18) | the id is forgotten at the STOP, and a copy of a closed connection is read late and runs |
| A replier that read a STOP sends no reply and no end | the STOP ends the request on the replier (rule 18) | the handler goes on and sends frames that nobody takes |
| A handler is stopped only when the requester that lives now stopped waiting | a process that is replaced sends no STOP (rule 17) | its STOP is read late and cancels the handler that the new process waits for |

The last row and the `unroutable` row above it are checked with zero repliers, and with one
replier that the first send does not reach. In the second case a replier exists and never runs
the request.

The tests also show that these states can happen:

- `completed` with zero replies, and with many replies
- `expired` with a crashed replier after one reply arrived
- `completed` after a retry of a `busy` request, with one and with two repliers
- a second `busy` after a retry
- `completed` after a connection drop lost the end, because it was sent again (without sending
  again, this state cannot happen)
- a replier that runs a request after the requester got `expired`
- `completed` after a replier refused a copy whose connection had closed
- a takeover after the handler started, and then `completed` with every reply: the end was lost
  and sent again
- a takeover whose copy is the one that runs, while the copy of the first process is unread
- `expired` for a takeover that never gets a connection
- `completed` after a takeover and a refusal: the refusal answers the copy of the first process,
  so it is not sent
- a handler stopped after its first reply, and one stopped before it started
- a STOP for a request that has ended: nothing changes
- a STOP lost with its connection: the handler runs to its end
- a copy of a closed connection read after the STOP: it does not run

They show that these states cannot happen:

- `completed` after a retry when one of two repliers already ran the request
- `busy` or `unroutable` after a takeover
- an outcome for a requester that stopped waiting
- an end from a handler that was stopped
- a stopped handler without a STOP: with a replier that has no stop bit, and in a takeover

### The C core

`tests/test_conformance.py` takes 28000 random runs of the model and makes the same calls on
`PeerState`, the Python layer over the C core. After every step the two agree on the outcome, the
replies received, the requests given to each handler and the replies after the outcome. Half of
the runs store replies and send them again, and half store none.

8000 of the runs can have a requester that stops waiting, with one or two repliers. The test
calls `abandon(stop=True)` and puts the STOP behind the copies that are not read yet. When the
replier gives `StopReceived`, the test calls `reply` once more and then `give_up`, and nothing
may go on the wire. The runs must reach a STOP before the handler started, before its first
reply, after a reply, for an id that has ended and for an id that is not known.

12000 of the runs can have a takeover, with one or two repliers. The requester gets a new
`PeerState` with no open request. The replier keeps its own. After the new connection, the new
`PeerState` sends the request with `sent_before=True`. A request that waits for a connection is
not in `PeerState`: `Peer` holds it, so the test sets `expired` at the deadline for it.

It does not replay:

- a first send without a connection: `PeerState.request` raises, and `Peer` turns that into
  `unroutable`. `tests/test_server.py` covers it;

- a copy or a STOP read from a closed connection: one `rf_peer` has one connection at a time.
  So the replay has no copy that is read after the STOP of its id;
- a replier without the stop bit: the C core always has it. `tests/test_stop.py` and
  `core/tests/test_stop.c` cover a peer of 0.1.26;
- a deadline that passes on one side only: the test uses one clock;
- calls that the model never makes, and frames that arrive in pieces. The C tests, the fuzz
  targets in `core/` and `tests/test_peer_state*.py` cover these.

### What it does not prove

- That a STOP cancels the handler. A STOP can be lost, or read before the copy, and the handler
  then runs to its end.
- A handler that does not end when it is cancelled. In the model a stopped handler is over. In
  the code it keeps its id while it runs (rule 7), and the core sends none of its frames.
- A process that sends a STOP while another process sends the same id. Rule 17 forbids it, and
  nothing checks it.
- Two requester processes that live at the same time (rule 16). In the model the first one is
  gone when the second one starts, and a replier has one connection at a time.
- A takeover after the first process had its outcome. The reason it is left out: a replier is
  then in the same state as when the frames of that outcome are lost in flight, which the
  model has.
- What two processes give to their callers together. Each process takes a reply once. A reply
  that the first process received can arrive again at the second one.
- What a second process gets from a replier that does not drop repeated ids. The model has no
  takeover there. In the Python package the call fails with `CallError`.
- A second process that knows that no copy was sent, and sends without the mark.
- Two requests at once. The model has one id, so it does not check that a reply goes to the
  right request.
- A replier that restarts after a crash with an empty store of ids.
- Two connections of one party that are live at the same time, with one store of ids
  (`Server(party_of=...)`). The model has one current connection for each replier. The tests in
  `tests/test_party.py` and in `core/tests/test_replier.c` check the code.
- Why a replier refuses. The model has refusals that can happen to any copy, not a store with a
  size or a longest deadline.
- A replier that restarts and then refuses a request that it ran before the restart.
- Sending again in more than one step. The model sends all stored replies and the end at once.
  A program that limits the replies it stores is the same as one that does nothing.
- The arithmetic of deadlines. The model assumes that the keep time covers the difference between
  the deadlines of two copies. It does not see a keep time that is too short, or senders whose
  clocks differ too much (rule 14).
- A replier that is connected but has no handler for the key. So the model does not show the
  `unroutable` that such a replier would send for a takeover copy without the mark.
- Repliers that differ: in one run, all of them drop repeated ids or none does.
- More than 2 repliers, more than 2 replies, more than one retry, or more than one fault of
  each kind.
- The bytes. The model has frames, not the header in [Wire format](wire-format.md).
- The C code in `core/`, beyond the runs in [The C core](#the-c-core).

## link check

The model is `models/link_check.py`. It checks the [link check rules](operations.md#link-check).
The link check rules are implemented in `src/rulfo/` and `core/`.

### Run it

```bash
uv run python models/link_check.py
```

```bash
uv run pytest -q tests/test_link_check_model.py
```

### What it checks

The model has two sides and one connection. Time is a tick. Reading, sending a due PING and
closing a silent connection happen before the next tick, in any order. One tick is one step of
rule 6.

Its faults are one crash, one cut (nothing arrives any more), up to 3 pauses (a side does not run
for any number of ticks) and one large frame in each run. The settings are small: a ping time of
1 to 3 ticks, a silence time of 2 to 9. The largest run has about 44000 states.

| Property | Statement | Fails without |
|---|---|---|
| No false report | A side reports silence only after a cut, or after the other side crashed, or paused for longer than its ping time between two of its PINGs. | the regular PING (rule 2), counting every byte (3), the other ping time in the limit (4), a pause that adds one step (6) |
| Not early | A side reports silence only after it ran without a byte for longer than its limit, less one tick for each of its pauses. | closing only above the limit (5), a pause that adds one step (6) |
| Not late | A side that ran without a byte for longer than its limit and one tick is not still waiting. | ignoring what the side sends (3) |
| Old peers | Without the bit in both prefaces there is no PING and no report. | checking the bit (1) |
| One PING | No two PINGs wait behind a large frame. | queuing one PING at a time (8) |

Without pauses, "Not early" says the same as the condition of rule 5. It finds only a check that
closes one tick early.

Two more checks:

- After a crash or a cut, each side that is alive ends the connection. This assumes that time
  passes and that a running side reads, sends and checks. It fails without the check (rule 5).
- With a limit of 1 ping time of the other side, a side can report another side that paused for
  less than its ping time. With 3 it cannot (rule 4).

The tests also show that these states can happen: a report after a cut, after a crash, and about a
side that did not run for long, and two sides that stop together and both go on.

### The code

`tests/test_link_check_conformance.py` takes 3000 random runs of the model and makes the same
calls on two `PeerState`, the Python layer over the C core: time passes, a side pauses or goes on,
a side crashes, the connection is cut. After every step the model and the code agree on which side
reported silence.

It does not replay large frames, two sides with different ping times, a check that happens before
the side reads what already arrived, or what a side does with a PING behind a large frame. The C
tests in `core/` and `tests/test_link_check.py` cover parts of these.

### What it does not prove

- Real times. A network that delays a PING for longer than the limit gives a report. The model
  delays a PING only behind a large frame and during a pause.
- More than 3 pauses. Each pause adds one step to the count, so many pauses with no read between
  them can give a report.
- Two clocks that run at different speeds.
- A reconnect. Rule 7 (open requests are sent again) is not in this model.
- The CLOCK frame. The model starts with the first PING of each side already sent.
- Rule 8 in full. In the model a PING waits only behind a large frame. In the code it waits
  until the transport took it.
- The bytes, and the C and Python code beyond the runs in [The code](#the-code).

## latest

The model is `models/latest.py`. It checks the [rules of `latest`](operations.md#latest).
The C core, `PeerState` and `Store` are built on these rules, and a test replays the model on
them. `Peer` and `Server` call `PeerState`: `tests/test_latest.py` has their asyncio tests.

### Run it

```bash
uv run python models/latest.py
```

```bash
uv run pytest -q tests/test_latest_model.py
```

### What it checks

The model has one holder with one key, and 1 or 2 watchers. Each watcher has one watch and one
connection to the holder.

The transport takes a frame at once and gives the frames in the order they were sent. Toward a
watcher it takes 1 or 2 frames (the room), then the holder waits. One action reads one frame.

Its faults: up to 4 changes of the key (puts and removes), up to 2 connections that end, one
restart of the holder with an empty store, one refusal, and up to 2 frames of another operation
that take room on the connection. Watcher 0 can stop reading, read again and close its watch.
The largest run has about 28000 states.

A connection that ends is replaced at once: both sides get the next connection in one step. A
takeover of a `Server` name is the same step. When the party that comes back is another holder
process, it is the restart.

| Property | Statement | Fails without |
|---|---|---|
| Settled is newest | A served watch with no mark, and no WATCH, UNWATCH or VALUE on the way, is live and has the value and version of the store. | a store whose versions go up (rule 2), the answer to a WATCH (5), reading the store when sending (6), the first VALUE taken whatever its version (9), not reading an old connection (10), a version for a remove (12) |
| Both sides agree | With no WATCH, UNWATCH or refusal on the way, the holder serves a watch when the watcher has it open and sent it on this connection, and only then. | not reading an old connection, on the holder (10), ending a refused watch (13), sending UNWATCH (14) |
| Live is current | A value that is marked live was sent on the connection that the watcher has now. | not reading an old connection, on the watcher (10), marking values as not live (11) |
| Versions go up | Two values that a watcher takes from one connection have rising versions. | rule 8 and rule 9, both off |
| Nothing after the close | No VALUE reaches the program after it closed the watch. | dropping a VALUE of a closed watch (14) |
| No protocol error | No side reads a frame that [Wire format](wire-format.md#latest) makes a protocol error. | checking the values bit (3), not reading an old connection, on the holder (10) |
| The wire is limited | At most the room of the connection waits for one watcher. | one mark for each watch instead of one frame for each change (6, 7) |

"The wire is limited" repeats the condition of rule 7: the holder sends only when there is room.
It finds only a holder that makes a frame for each change.

"Versions go up" needs two broken rules, because rules 8 and 9 say the same on the two sides. The
tests show that each one alone is enough.

Three more checks:

- A watcher that reads and keeps its watch is live with the newest value, again and again. This
  assumes that each side does the work that is due: it reads, sends its WATCH again, and serves
  a due watch when there is room. A watcher is excused while it does not read, after it closed
  the watch and after a refusal. It fails without the WATCH after a reconnect (rule 4), and
  without rules 5, 6, 9 and 10.
- With two watchers, the one that reads gets the newest value while the other one never reads. It
  fails when the holder serves the watchers in turn and waits for each (rule 7).
- With a watcher that does not read and no room, the design still makes every change. A `put`
  that waits for room cannot (rule 7).

The holder can remove the mark before it waits for room, and read the store when it sends. The
model has this order too, and it loses no change, also when the connection ends in between.

The tests also show that these states can happen:

- a watcher that has version 1 and gets version 3 next, on one connection
- "no value" after a remove, and then a value again
- a watcher that is not live and still has its last value
- a refused watch that is over and keeps its last value
- a lower version taken after a restart of the holder
- a change that waits as a mark while a VALUE, or a frame of another operation, takes the room
- a VALUE that is on the way when the program closes the watch
- a connection that ends while its watcher does not read. The first check above says that the
  watcher gets the newest value when it reads again.

With a holder that has no values bit, no state has a WATCH on the way or a live watch.

### The replay

`tests/test_latest_conformance.py` takes 1500 random runs of the model for each of 4 settings, and
makes the same calls on one `Store` and, for each watcher, two `PeerState`: the watcher, and the
object that the holder has for that party. All holder objects share the store, as the parties of
a `Server` do.

| Action | Call |
|---|---|
| `put`, `remove` | `Store.put`, `Store.remove`. The store tells each `PeerState` that keeps a watch of the key, which marks it. |
| `watch_again_N` | the watcher wrote the WATCH when the handshake ended. The test puts it on the wire now. |
| `holder_reads_N` | holder: `PeerState.receive` with one WATCH or UNWATCH frame |
| `pump_N` | holder: `PeerState.send_due`, which reads the store and calls `rf_value` |
| `refuse_N` | holder: `PeerState.refuse_watch` |
| `deliver_N` | watcher: `PeerState.receive` with one frame |
| `close_0` | watcher: `PeerState.unwatch` |
| `drop_N` | `disconnected` and `connected` on both sides, then the prefaces and the CLOCKs |
| `restart` | a new `Store` and a new holder `PeerState` for each party, then as `drop_N` |
| `stall_0`, `resume_0` | nothing: the test gives the watcher a frame only in `deliver_N` |
| `send_other_N` | the test puts a REPLY to an unknown request on the wire |

After every action the model and the code agree on the version of the store, on whether the
holder keeps the watch and has a mark for it, on the kind, version and flags of each frame on the
way, and on the watcher: its value, the live mark, and whether the watch is open, closed or
refused.

The room is a number of the model: `PeerState` gives its bytes at once and does not know how many
wait. `Peer` will call `send_due` only when its send buffer is below the limit.

Where the code differs from the model, by design:

- The model sends the WATCH of a new connection in a step of its own. `PeerState` writes it when
  the handshake ends, and the test holds the bytes back until that step. So the test finishes
  the handshake also for a watcher that does not read.
- A watch that the program closes between those two steps gives a WATCH and an UNWATCH in the
  code, and no frame in the model. The test gives both to the holder in the same step. The
  holder then keeps no watch and has sent nothing, as in the model.
- After a refusal the model's watcher keeps its last value. `PeerState` keeps nothing of a watch
  that is over. The program has the value from its last `ValueReceived` event.
- `PeerState.send_due` is the order `at_once` of the model: it reads, sends and removes the mark
  in one call. The order `mark_first` is not replayed.
- The store of the model has one key. A key with no value has the highest version of the store,
  which is the version of the model's key.

It does not replay the actions of the broken variants, bytes cut inside a frame, more than one
key, or more than one watch on a connection. `tests/test_peer_state_latest.py` and
`tests/test_store.py` cover the last three, the limits, a side that is holder and watcher, and a
peer without the values bit.

### What it does not prove

- More than one key, and more than one watch of a watcher. So it does not check that a VALUE goes
  to the right watch, or that versions are for the whole store.
- A side that is holder and watcher at once. The two directions share the room, which the model
  has as frames of another operation.
- A holder that learns later than the watcher that the connection ended, and a time with no
  connection. In the model both sides get the next connection in one step.
- Two holder processes that take turns. A restart is always a new, empty store.
- A watcher process that is replaced by a new one with no value. For the holder that is a
  connection that ends.
- Traffic. Every reconnect sends every value again, and the model does not count bytes. A
  connection that ends again and again before a large value arrived never delivers it.
- Other frames that fill the connection for ever. The model has a fixed number of them.
- A watcher that sends a refused watch again. Rule 13 forbids it. The model has only the watcher
  that obeys.
- An UNWATCH that the transport does not take. In the model it is sent at once.
- A watch id used for a second watch (rule 3).
- The limits of a holder: the number of watches, of keys and of bytes. A refusal can happen to any
  served watch.
- Real times, the link check and requests. A connection that the link check closes is a
  connection that ends.
- More than 4 changes, 2 ended connections, one restart or one refusal.
- The bytes, and the C and Python code beyond the runs in [The replay](#the-replay). `Peer` and
  `Server` are tested in `tests/test_latest.py`, not replayed.

## work

The model is `models/work.py`. It checks the [work rules](operations.md#work). The call is
`Server.request_one` in `src/rulfo/_server.py`.

### Run it

```bash
uv run python models/work.py
```

```bash
uv run pytest -q tests/test_work_model.py tests/test_work.py
```

### What it checks

The model has one task and 1 to 3 workers, offered in order. A worker runs the task, refuses it as
busy, says that it has no handler, or has no connection. An answer can be lost, and the wait for a
worker can end at any time.

| Property | Statement | Fails without |
|---|---|---|
| At most one | The task ran on one worker or on none. | stopping after `expired` (rule 3), a handler that refuses before any work |
| Refused | After `busy` or `unroutable` no worker ran the task. | a handler that refuses before any work |

The tests also show that these states can happen: the second worker runs a task that the first
refused, each of the four outcomes, and an `expired` task that ran.

### The code

`tests/test_work.py` runs `Server.request_one` with every mix of up to 3 workers that run, refuse
as busy, have no handler, have no connection or never end. For each mix it compares the outcome and
the worker that ran the task with the rules. It does not replay runs of the model.

### What it does not prove

- A copy sent again after a reconnect, and a refusal of such a copy. The
  [request model](#request) checks these for each connection.
- Calls that run at the same time, and whose turn it is.
- A worker that is offered the same task under two names.

## chunks

The model is `models/chunks.py`: a large body sent in chunks, which goes on after a reconnect.
Built in the C core for request bodies (`max_bodies` above 0, not the default).

### Run it

```bash
uv run python models/chunks.py
```

```bash
uv run pytest -q tests/test_chunks_model.py
```

### Rules

1. C1. On each connection the sender first offers the body.
2. C2. The receiver answers the offer, and each chunk, with the number of chunks that it has taken,
   from the first one without a gap.
3. C3. The sender sends no chunk on a connection before it read that number. It goes on from there.
4. C4. The receiver keeps its chunks when a connection ends.
5. C5. After the whole body, the receiver gives it to its program once, keeps no chunk, and keeps
   the fact.
6. C6. At most a window of chunks is sent beyond the last number that the sender read.
7. C7. An offer has a tag that names the body. An offer with another tag drops the chunks held.
8. C8. At the deadline the sender sends nothing more, and the receiver drops the chunks.
9. C9. A receiver can refuse an offer, and a sender can stop. Then C8 holds for both. As in rule
   11 of `request`, a refusal answers only the first copy: after a refusal of a later one, and
   after a lost one, the deadline ends the sender. A STOP can be lost: then the deadline ends the
   receiver.

### What it checks

The model has one id, a body of 1 to 4 chunks, up to 2 cuts, one restart of the receiver, one
restart of the sender (another body under the same id), one refusal, one stop and the deadline of
each side. A cut loses what is on the way, in both directions.

| Property | Statement | Fails without |
|---|---|---|
| No gap | Each chunk that arrives for a body that goes on is the one needed next. | C3, not reading an old connection |
| One body | The chunks that are joined are of one body. | C7 |
| Goes on | No chunk that the sender knows had arrived is sent again. | C4 |
| Given once | The program gets a body once for the id, and once more after each restart at most. | C5 |
| Freed | A receiver for which the body is over holds no chunk of it. | C8 and C9 on the receiver |
| Ends | A sender whose body is over sends no chunk. | C8 and C9 on the sender |
| Arrives | The program gets a body, with no refusal, stop or deadline. | |

### What it does not prove

- How long the receiver keeps the fact of C5, and that every side's deadline passes.
- The sender keeps the whole body: a restarted receiver needs it from the first chunk.
- The window (C6) only limits what is sent: no property says how much memory it takes.
- Bodies in both directions at once, and two bodies on one connection.
- That a PING waits for one chunk at most. That is about the order of frames in the send buffer.
- Two receivers of one id. `core/tests/test_chunks.c` has two connections that share one store.
- Bytes, and the Python package, which sends no chunks yet.

### The code

`tests/test_chunks_conformance.py` takes 400 random runs of the model and does each step on two
peers of the C core: a chunk is one DATA of 256 KiB, so the core's window is 4 chunks. After each
step it compares the frames on the way, the bytes that the replier holds and what the requester
can send.

## network

The model is `models/network.py`: the newest value of a key over a connection that loses, reorders
and repeats messages, such as UDP. Not built.

### Run it

```bash
uv run python models/network.py
```

```bash
uv run pytest -q tests/test_network_model.py
```

### Rules

1. N1. The watcher takes a version only when it is higher than the one it has. It answers each
   message with the version that it has.
2. N2. The holder sends its newest version again until the watcher answered with it.
3. N3. A version is the number of the holder's start, then the count within that start. A later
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

The model is `models/quorum.py`: one task to several parties, done when enough of them completed
it. Not built.

### Run it

```bash
uv run python models/quorum.py
```

```bash
uv run pytest -q tests/test_quorum_model.py
```

### Rules

1. Q1. Each party gets its own request. All have one deadline.
2. Q2. The call ends `reached` when the number needed answered `completed`.
3. Q3. The call ends `unreachable` as soon as more parties answered `busy` or `unroutable` than
   can be spared (the parties less the number needed). A refusing party is not asked again.
4. Q4. At the deadline, with neither, the call ends `expired`.
5. Q5. The outcome does not change. A later answer is dropped.
6. Q6. With the outcome the call says of each party `completed`, `refused` or `unknown`. A party
   without an answer is `unknown`: it may have done the task.

A program that no longer needs a party sends it a STOP, which the [request model](#request)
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

The model is `models/stream_body.py`: a body that is still being produced, such as live audio,
sent piece by piece, with text coming back while it is sent. Not built.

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

1. S1. The length is not known. The end of the body is a frame of its own.
2. S2. The receiver gives each piece to its program as it arrives. The body is whole only when the
   end arrived.
3. S3. The receiver answers each piece with the number of pieces it took, and the end with "done".
4. S4. The sender keeps only the pieces that were not taken, at most a window of them. A program
   that produces into a full window fails the body.
5. S5. A cut, an overflow and a stop fail the body. A sender that gives up says so when it can.
6. S6. The sender takes the body for delivered only on "done".
7. S7. The receiver takes pieces also while the sender did not read its text.
8. S8. Each side has a deadline.

### What it checks

The model has a body of 1 to 4 pieces, one cut, one stop and the deadline of each side.

| Property | Statement | Fails without |
|---|---|---|
| Bounded | The sender keeps at most a window of pieces. | S4 |
| Whole is whole | A body taken for whole has every piece of an ended body. | S2 |
| Done is true | A body that the sender takes for delivered is whole. | S6 |
| Arrives | The whole body arrives when the window holds it, also if the text is never read. | S7 |
| Receiver ends | The receiver's body ends, whole or failed. | S8 |

The tests also show that the receiver can have the whole body while the sender takes it for
failed: the answer did not arrive in time.

### What it does not prove

- How fast the pieces are produced and taken: so how large the window must be.
- How much memory the text takes when nobody reads it.
- Two bodies on one connection, bytes and any code.

## stored queue

The model is `models/stored_queue.py`: a message is stored by the sender and sent again until its
handler ran. Not built.

It is **at least once**: a handler of such a queue must accept the same message again.

### Run it

```bash
uv run python models/stored_queue.py
```

```bash
uv run pytest -q tests/test_stored_queue_model.py
```

### Rules

1. U1. A message is queued when the sender has stored it.
2. U2. It leaves the store only after the answer `ran`. `busy` does not remove it.
3. U3. A message without that answer is sent again, each time as a request with the same id.
4. U4. The receiver does not run an id that it remembers.
5. U5. The receiver answers `ran` only after the handler finished.

### What it checks

The model has 1 or 2 messages. Connections can be cut, the sender can restart, the receiver can
crash while a handler runs, refuse a message as busy, and forget a finished id.

| Property | Statement | Fails without |
|---|---|---|
| Never lost | A queued message whose handler never finished is in the store. | U2, U5 |
| Runs once | A message runs once, and once more for each time the receiver forgot it at most. | U4 |
| Arrives | Every message runs, when the faults stop. | U3 |

Forgetting is the normal case, not a fault: a [request](#request) keeps an id only until its
deadline and the keep time passed. A message that is sent again later runs again.

### What it does not prove

- Two receivers. With [workers](#work), a message whose answer was lost can go to another worker
  and run there too.
- Order. A second message can run before the first one.
- A limit of the store, and what happens to a message that fails every time.
- A store that loses what it said it wrote, and any code.

## publish

The model is `models/publish.py`: events that are not stored, sent to every subscriber. Not built.

### Run it

```bash
uv run python models/publish.py
```

```bash
uv run pytest -q tests/test_publish_model.py
```

### Rules

1. P1. The publisher never waits for a subscriber.
2. P2. Each subscriber has a queue of limited size. A full queue drops its oldest event.
3. P3. Events have numbers, one after the other. A subscriber counts what it missed from them.
4. P4. No event is sent twice. A queue lasts for one connection.
5. P5. On each connection the publisher first says its newest number.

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

The model is `models/streams.py`: one request over two ordered streams of one connection, as QUIC
offers them. Not built.

### Run it

```bash
uv run python models/streams.py
```

```bash
uv run pytest -q tests/test_streams_model.py
```

### Rules

Today's rules take one ordered stream for granted. With several streams they need these:

1. R1. No frame of another stream is read before the CLOCK of the connection.
2. R2. All frames of one id in one direction go on one stream: the request and its STOP, the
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
