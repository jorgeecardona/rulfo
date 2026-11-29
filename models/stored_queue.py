"""Model of a stored queue: a message is kept on disk and sent again until it was handled.

``rulfo`` keeps no message after its deadline yet: the rules here are the design, checked before
the code. ``Rules()`` is the design. Every other value of a field switches one rule off, and a
test shows which property then fails.

One sender with a store that survives its restart, and one receiver that remembers an id while its
handler runs and for a while after. Each send of a stored message is one request with the same id.
A message is queued when it is stored (rule U1). The rules are in ``docs/model.md``.

Run: python models/stored_queue.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from musil import Action, LivenessResult, Model, Result, check, check_liveness

type Answer = Literal["ran", "busy"]
type Known = Literal["running", "done"]


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the number of messages and the faults of a run.

    - ``removes_on_answer``: it leaves the store only after an answer (rule U2). False removes it
      when it is sent.
    - ``removes_on_ran_only``: only the answer ``ran`` removes it, not ``busy`` (U2).
    - ``resends``: a message without the answer ``ran`` is sent again (U3).
    - ``keeps_ids``: the receiver does not run an id that it remembers (U4).
    - ``answers_only_finished``: ``ran`` is answered only after the handler finished (U5).
    - ``cuts``, ``restarts`` (sender), ``crashes`` (receiver), ``forgets`` (the keep time of an
      id ends), ``refusals`` (``busy``): how often each can happen.
    """

    messages: int = 2
    removes_on_answer: bool = True
    removes_on_ran_only: bool = True
    resends: bool = True
    keeps_ids: bool = True
    answers_only_finished: bool = True
    cuts: int = 1
    restarts: int = 1
    crashes: int = 1
    forgets: int = 1
    refusals: int = 1


@dataclass(frozen=True)
class Message:
    """One message, on both sides and on the way."""

    queued: bool = False  # the program was told that it is queued
    stored: bool = False
    sent: bool = False  # sent once in this life of the sender
    wire: bool = False  # on the way to the receiver
    answer: Answer | None = None  # on the way to the sender
    known: Known | None = None  # what the receiver remembers of its id
    ran: int = 0  # how often its handler finished
    forgot: int = 0  # how often the receiver forgot it after a finish


@dataclass(frozen=True)
class World:
    """The messages and the faults that happened."""

    messages: tuple[Message, ...]
    cuts: int = 0
    restarts: int = 0
    crashes: int = 0
    forgets: int = 0
    refusals: int = 0


def _put(w: World, i: int, message: Message) -> World:
    return replace(w, messages=(*w.messages[:i], message, *w.messages[i + 1 :]))


def _queue(i: int) -> Action[World]:
    def apply(w: World) -> World:
        return _put(w, i, replace(w.messages[i], queued=True, stored=True))

    return Action(f"queue_{i}", lambda w: not w.messages[i].queued, apply, fair="weak")


def _send(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        m = w.messages[i]
        again = rules.resends or not m.sent
        return m.stored and again and not m.wire and m.answer is None

    def apply(w: World) -> World:
        m = replace(w.messages[i], wire=True, sent=True, stored=rules.removes_on_answer)
        return _put(w, i, m)

    return Action(f"send_{i}", guard, apply, fair="weak")


def _start(rules: Rules, i: int) -> Action[World]:
    """The receiver reads a copy: it starts the handler, or knows the id."""

    def apply(w: World) -> World:
        m = replace(w.messages[i], wire=False)
        if m.known is None:
            m = replace(m, known="running")
        elif m.known == "done" or not rules.answers_only_finished:
            m = replace(m, answer="ran")
        return _put(w, i, m)

    return Action(f"start_{i}", lambda w: w.messages[i].wire, apply, fair="weak")


def _refuse(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        m = w.messages[i]
        return m.wire and m.known is None and w.refusals < rules.refusals

    def apply(w: World) -> World:
        w = _put(w, i, replace(w.messages[i], wire=False, answer="busy"))
        return replace(w, refusals=w.refusals + 1)

    return Action(f"refuse_{i}", guard, apply)


def _finish(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        m = w.messages[i]
        known: Known | None = "done" if rules.keeps_ids else None
        return _put(w, i, replace(m, ran=m.ran + 1, known=known, answer="ran"))

    return Action(f"finish_{i}", lambda w: w.messages[i].known == "running", apply, fair="weak")


def _read(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        m = w.messages[i]
        done = m.answer == "ran" or not rules.removes_on_ran_only
        return _put(w, i, replace(m, answer=None, stored=m.stored and not done))

    return Action(f"read_{i}", lambda w: w.messages[i].answer is not None, apply, fair="weak")


def _cut(rules: Rules) -> Action[World]:
    """The connection ends: what is on the way is lost."""

    def guard(w: World) -> bool:
        on_the_way = any(m.wire or m.answer is not None for m in w.messages)
        return w.cuts < rules.cuts and on_the_way

    def apply(w: World) -> World:
        lost = tuple(replace(m, wire=False, answer=None) for m in w.messages)
        return replace(w, messages=lost, cuts=w.cuts + 1)

    return Action("cut", guard, apply)


def _restart(rules: Rules) -> Action[World]:
    """The sender restarts: it has what is stored, and nothing else."""

    def apply(w: World) -> World:
        lost = tuple(replace(m, sent=False, wire=False, answer=None) for m in w.messages)
        return replace(w, messages=lost, restarts=w.restarts + 1)

    return Action("restart", lambda w: w.restarts < rules.restarts, apply)


def _crash(rules: Rules) -> Action[World]:
    """The receiver restarts: running handlers and remembered ids are gone."""

    def apply(w: World) -> World:
        lost = tuple(
            replace(m, wire=False, answer=None, known=None, forgot=m.forgot + (m.known == "done"))
            for m in w.messages
        )
        return replace(w, messages=lost, crashes=w.crashes + 1)

    return Action("crash", lambda w: w.crashes < rules.crashes, apply)


def _forget(rules: Rules, i: int) -> Action[World]:
    """The keep time of a finished id ends. For a resend after the deadline this is normal."""

    def guard(w: World) -> bool:
        return w.messages[i].known == "done" and w.forgets < rules.forgets

    def apply(w: World) -> World:
        m = w.messages[i]
        w = _put(w, i, replace(m, known=None, forgot=m.forgot + 1))
        return replace(w, forgets=w.forgets + 1)

    return Action(f"forget_{i}", guard, apply)


def _invariants() -> dict[str, Callable[[World], bool]]:
    def never_lost(w: World) -> bool:
        """A queued message whose handler never finished is in the store."""
        return all(not m.queued or m.ran > 0 or m.stored for m in w.messages)

    def runs_once(w: World) -> bool:
        """A message runs once, and once more for each time the receiver forgot it at most."""
        return all(m.ran <= 1 + m.forgot for m in w.messages)

    return {"never-lost": never_lost, "runs-once": runs_once}


def stored_queue_model(rules: Rules | None = None) -> Model[World]:
    """One sender, one receiver and their messages under ``rules``."""
    rules = rules or Rules()
    actions = [_cut(rules), _restart(rules), _crash(rules)]
    for i in range(rules.messages):
        actions += [
            _queue(i),
            _send(rules, i),
            _start(rules, i),
            _refuse(rules, i),
            _finish(rules, i),
            _read(rules, i),
            _forget(rules, i),
        ]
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
