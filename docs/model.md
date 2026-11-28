# Model

This page says what each model proves and what it does not. The models are in `models/`, written
with [musil](https://pypi.org/project/musil/). The rules they check are in
[Operations](operations.md).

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

Two more faults are off by default and on in their tests:

- A takeover (rule 16), up to 2 in the tests. The requester process is gone, with its connections
  and with what it received. A new process has the request and no connection. When it gets a
  connection to a replier, it sends a copy on it. The outcome is the one that the new process
  gets.
- A first send without a connection. The requester sends no copy, and the outcome is
  `unroutable`.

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

They show that these states cannot happen:

- `completed` after a retry when one of two repliers already ran the request
- `busy` or `unroutable` after a takeover

### The C core

`tests/test_conformance.py` takes 20000 random runs of the model and makes the same calls on
`PeerState`, the Python layer over the C core. After every step the two agree on the outcome, the
replies received, the requests given to each handler and the replies after the outcome. Half of
the runs store replies and send them again, and half store none.

8000 of the runs can have a takeover, with one or two repliers. The requester gets a new
`PeerState` with no open request. The replier keeps its own. After the new connection, the new
`PeerState` sends the request with `sent_before=True`. A request that waits for a connection is
not in `PeerState`: `Peer` holds it, so the test sets `expired` at the deadline for it.

It does not replay:

- a first send without a connection: `PeerState.request` raises, and `Peer` turns that into
  `unroutable`. `tests/test_server.py` covers it;

- a copy read from a closed connection: one `rf_peer` has one connection at a time;
- a deadline that passes on one side only: the test uses one clock;
- calls that the model never makes, and frames that arrive in pieces. The C tests, the fuzz
  targets in `core/` and `tests/test_peer_state*.py` cover these.

### What it does not prove

- A requester that stops waiting (rule 15). It sends nothing, so the repliers behave as in a
  run where it keeps waiting.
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
