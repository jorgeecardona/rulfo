"""Model of a stored queue: a message is kept on disk and sent again until it was handled.

``rulfo`` keeps no message after its deadline yet: the rules here are the design, checked before
the code. ``Rules()`` is the design. Every other value of a field switches one rule off, and a
test shows which property then fails.

One sender with a store that survives its restart, and one receiver that remembers the ids it ran
for a while. Each send of a stored message is one request with the same id. The rules are in
``docs/model.md``.

Run: python models/stored_queue.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from musil import Action, LivenessResult, Model, Result, check, check_liveness


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the number of messages and the faults of a run.

    - ``stores_first``: the message is stored before the program is told that it is queued (U1).
    - ``removes_on_answer``: it leaves the store only after the answer (U2). False removes it
      when it is sent.
    - ``resends``: a message without an answer is sent again (U3).
    - ``keeps_ids``: the receiver does not run an id that it remembers (U4).
    - ``cuts``, ``restarts`` (sender), ``forgets`` (the receiver restarts, or the keep time of an
      id ends): how often each can happen.
    """

    messages: int = 2
    stores_first: bool = True
    removes_on_answer: bool = True
    resends: bool = True
    keeps_ids: bool = True
    cuts: int = 2
    restarts: int = 1
    forgets: int = 1


@dataclass(frozen=True)
class Message:
    """One message, on both sides and on the way."""

    queued: bool = False  # the program was told that it is queued
    stored: bool = False
    memory: bool = False  # the sender has it in memory
    sent: bool = False  # sent once in this life of the sender
    wire: bool = False  # on the way to the receiver
    answer: bool = False  # on the way to the sender
    known: bool = False  # the receiver remembers its id
    ran: int = 0


@dataclass(frozen=True)
class World:
    """The messages and the faults that happened."""

    messages: tuple[Message, ...]
    cuts: int = 0
    restarts: int = 0
    forgets: int = 0


def _put(w: World, i: int, message: Message) -> World:
    return replace(w, messages=(*w.messages[:i], message, *w.messages[i + 1 :]))


def _queue(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        message = replace(w.messages[i], queued=True, memory=True, stored=rules.stores_first)
        return _put(w, i, message)

    return Action(f"queue_{i}", lambda w: not w.messages[i].queued, apply, fair="weak")


def _store(i: int) -> Action[World]:
    """A sender that tells the program first stores the message later."""

    def guard(w: World) -> bool:
        m = w.messages[i]
        return m.queued and m.memory and not m.stored and not m.sent

    def apply(w: World) -> World:
        return _put(w, i, replace(w.messages[i], stored=True))

    return Action(f"store_{i}", guard, apply, fair="weak")


def _send(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        m = w.messages[i]
        has = m.stored or m.memory
        again = rules.resends or not m.sent
        return m.queued and has and again and not m.wire and not m.answer

    def apply(w: World) -> World:
        m = replace(w.messages[i], wire=True, sent=True)
        if not rules.removes_on_answer:
            m = replace(m, stored=False, memory=False)
        return _put(w, i, m)

    return Action(f"send_{i}", guard, apply, fair="weak")


def _receive(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        m = w.messages[i]
        ran = m.ran if m.known else m.ran + 1
        return _put(w, i, replace(m, wire=False, answer=True, ran=ran, known=rules.keeps_ids))

    return Action(f"receive_{i}", lambda w: w.messages[i].wire, apply, fair="weak")


def _read(i: int) -> Action[World]:
    def apply(w: World) -> World:
        m = replace(w.messages[i], answer=False, stored=False, memory=False)
        return _put(w, i, m)

    return Action(f"read_{i}", lambda w: w.messages[i].answer, apply, fair="weak")


def _cut(rules: Rules) -> Action[World]:
    """The connection ends: what is on the way is lost."""

    def guard(w: World) -> bool:
        return w.cuts < rules.cuts and any(m.wire or m.answer for m in w.messages)

    def apply(w: World) -> World:
        lost = tuple(replace(m, wire=False, answer=False) for m in w.messages)
        return replace(w, messages=lost, cuts=w.cuts + 1)

    return Action("cut", guard, apply)


def _restart(rules: Rules) -> Action[World]:
    """The sender restarts: it has what is stored, and nothing else."""

    def apply(w: World) -> World:
        lost = tuple(
            replace(m, memory=False, sent=False, wire=False, answer=False) for m in w.messages
        )
        return replace(w, messages=lost, restarts=w.restarts + 1)

    return Action("restart", lambda w: w.restarts < rules.restarts, apply)


def _forget(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        forgot = tuple(replace(m, known=False) for m in w.messages)
        return replace(w, messages=forgot, forgets=w.forgets + 1)

    return Action("forget", lambda w: w.forgets < rules.forgets, apply)


def _invariants() -> dict[str, Callable[[World], bool]]:
    def never_lost(w: World) -> bool:
        """A queued message that did not run is still somewhere: stored, in memory or on the way."""
        return all(not m.queued or m.ran > 0 or m.stored or m.memory or m.wire for m in w.messages)

    def runs_once(w: World) -> bool:
        """A message runs once, and once more for each time the receiver forgot at most."""
        return all(m.ran <= 1 + w.forgets for m in w.messages)

    return {"never-lost": never_lost, "runs-once": runs_once}


def stored_queue_model(rules: Rules | None = None) -> Model[World]:
    """One sender, one receiver and their messages under ``rules``."""
    rules = rules or Rules()
    actions = [_cut(rules), _restart(rules), _forget(rules)]
    for i in range(rules.messages):
        actions += [_queue(rules, i), _store(i), _send(rules, i), _receive(rules, i), _read(i)]
    return Model(
        init=World(messages=(Message(),) * rules.messages),
        actions=actions,
        invariants=_invariants(),
        terminal=lambda w: all(m.queued for m in w.messages),
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(stored_queue_model(rules))


def check_arrives(rules: Rules | None = None) -> LivenessResult[World]:
    """Every message runs, when cuts, restarts and forgets stop."""
    model = stored_queue_model(rules)
    own = [a.name for a in model.actions or () if a.fair]
    return check_liveness(model, goal=lambda w: all(m.ran > 0 for m in w.messages), fair=own)


def main() -> int:
    print("=== safety: 2 messages ===")
    print(check_safety())

    print("\n=== every message runs ===")
    print(check_arrives())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
