# Quorum

Use `request_quorum` to send one task to several parties and go on as soon as enough of them
completed it. An example is a training round: ask 3 clients, go on when 2 answered.

The rules are in the [quorum model](model.md#quorum). Each party gets its own request with the same
deadline, so nothing new goes on the wire.

## Send a task

`request_quorum` takes one `Peer` for each party, a key, a body of bytes, how many must complete
the task (`need`) and a deadline.

```python
quorum = await rulfo.request_quorum(peers, "train", b"round 1", need=2, timeout=60)
if quorum.outcome is rulfo.QuorumOutcome.REACHED:
    replies = [result.one() for result in quorum.results if result is not None]
```

The call returns when it has an outcome:

| Outcome | When |
|---|---|
| `REACHED` | `need` parties completed the task. |
| `UNREACHABLE` | So many parties refused (`busy` or `unroutable`) that `need` can never complete it. |
| `EXPIRED` | The deadline passed with neither. |

The outcome never changes. An answer that arrives later is dropped.

## What it knows of each party

`quorum.results` has the `Result` of each party, in the order of the call. It is `None` for a party
that gave none before the outcome. `quorum.known` says one word for each party:

| Word | Meaning |
|---|---|
| `COMPLETED` | The party completed the task. |
| `REFUSED` | The party did nothing of the task and never will. |
| `UNKNOWN` | No answer arrived. The party may have done the task. |

Two outcomes need care:

- `UNREACHABLE` can follow work. One party completed the task and enough others refused.
- `EXPIRED` can happen although enough parties completed the task: their answers did not arrive.

## Parties that are no longer needed

With the outcome, each party without an answer gets a STOP. A party that reads it before it runs
the task never runs it. A party that already runs may finish, and its answer is dropped. Treat an
`UNKNOWN` party as one that may have done the task.

Cancelling the call stops every party the same way.

## Refused calls

The call raises before it sends anything when:

- `need` is below 1 or above the number of parties (`ValueError`).
- The list has one party twice: the same `Peer`, or two names of one `party_of` (`ValueError`).
- The key and body cannot be sent (`ValueError`).
- The body is a `Body` (`TypeError`).

Two separate `Peer` objects that reach one process count as two parties. The call cannot see it.

A connection that drops during the call needs no handling: each request stays open across a
reconnect, and the party runs it once.

## Run it

```bash
uv run python examples/quorum.py
```

```python
--8<-- "examples/quorum.py"
```

It prints:

```text
2 of 3 trained: reached (completed, completed, unknown)
2 of 3 refused: unreachable (refused, refused, unknown)
1 trained, 2 refused: unreachable (completed, refused, refused)
none answers: expired (unknown, unknown)
one party twice: ValueError: one party is in the list twice
```

## What is not covered

- A `Server` method that takes names. Pass the `Peer` of each party.
- A `Body` and streamed replies.
- A request sent to a second party when the first is slow.
