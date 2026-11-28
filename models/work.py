"""Model of ``work``: one task, offered to one worker at a time.

The rules are in ``docs/operations.md``. ``Rules()`` is the design. Every other value of a field
switches one rule off or adds a fault, and a test shows which property then fails.

Each worker is a replier of ``request`` with its own connection. What a copy and a refusal do on
one connection is checked in ``request_reply.py``: here a worker that loses its connection only
loses its answer. What the model leaves out is listed in ``docs/model.md``.

Run: python models/work.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from musil import Action, Model, Result, check

type Answer = Literal["completed", "busy", "unroutable"]
type Outcome = Literal["completed", "busy", "expired", "unroutable"]

REFUSALS: frozenset[Outcome] = frozenset({"busy", "unroutable"})


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the number of workers and the faults of a run.

    - ``next_after``: the outcomes of one offer after which the next worker is tried (rule W2).
    - ``refuses_before_work``: a worker says ``busy`` only when it did nothing of the task. False
      is a handler that raises ``Busy`` after it did a part.
    - ``losses``: how many answers can be lost with their connection.
    - ``offline``: whether a worker can have no connection when its turn comes.
    """

    workers: int = 2
    next_after: frozenset[Outcome] = REFUSALS
    refuses_before_work: bool = True
    losses: int = 1
    offline: bool = True


@dataclass(frozen=True)
class Worker:
    """One worker. ``copy`` is a copy of the task that it did not read yet."""

    copy: bool = False
    running: bool = False
    ran: bool = False
    answer: Answer | None = None
    lost: bool = False  # its connection ended: no answer arrives any more


@dataclass(frozen=True)
class World:
    """The call of ``work`` and the workers.

    ``turn`` is the next worker to offer to, ``at`` the one whose answer the call waits for.
    """

    workers: tuple[Worker, ...]
    turn: int = 0
    at: int | None = None
    busy_seen: bool = False
    outcome: Outcome | None = None
    losses: int = 0


def _put(world: World, i: int, worker: Worker) -> World:
    workers = (*world.workers[:i], worker, *world.workers[i + 1 :])
    return replace(world, workers=workers)


def _ran(world: World) -> int:
    return sum(worker.ran for worker in world.workers)


def _waits(w: World) -> bool:
    return w.outcome is None and w.at is None


# --- the call ----------------------------------------------------------------


def _offer(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return _waits(w) and w.turn < rules.workers

    def apply(w: World) -> World:
        w = _put(w, w.turn, replace(w.workers[w.turn], copy=True))
        return replace(w, at=w.turn, turn=w.turn + 1)

    return Action("offer", guard, apply)


def _skip(rules: Rules) -> Action[World]:
    """The worker has no connection: nothing is sent to it."""

    def guard(w: World) -> bool:
        return rules.offline and _waits(w) and w.turn < rules.workers

    def apply(w: World) -> World:
        return replace(w, turn=w.turn + 1)

    return Action("skip", guard, apply)


def _no_one_left(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return _waits(w) and w.turn == rules.workers

    def apply(w: World) -> World:
        return replace(w, outcome="busy" if w.busy_seen else "unroutable")

    return Action("no_one_left", guard, apply)


def _end_offer(rules: Rules, w: World, outcome: Outcome) -> World:
    """Rule W2: the next worker, or this outcome is the outcome of the call."""
    if outcome in rules.next_after:
        return replace(w, at=None, busy_seen=w.busy_seen or outcome == "busy")
    return replace(w, at=None, outcome=outcome)


def _receive(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.workers[i].answer is not None and not w.workers[i].lost

    def apply(w: World) -> World:
        answer = w.workers[i].answer
        waited = w.at == i and w.outcome is None
        w = _put(w, i, replace(w.workers[i], answer=None))
        return _end_offer(rules, w, answer) if answer is not None and waited else w

    return Action(f"receive_{i}", guard, apply)


def _expire(rules: Rules) -> Action[World]:
    """The wait for the worker ends without an answer. It can happen at any time."""

    def guard(w: World) -> bool:
        return w.outcome is None and w.at is not None

    def apply(w: World) -> World:
        return _end_offer(rules, w, "expired")

    return Action("expire", guard, apply)


# --- the workers -------------------------------------------------------------


def _run(i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.workers[i].copy

    def apply(w: World) -> World:
        return _put(w, i, replace(w.workers[i], copy=False, running=True, ran=True))

    return Action(f"run_{i}", guard, apply)


def _refuse(i: int, answer: Answer) -> Action[World]:
    def guard(w: World) -> bool:
        return w.workers[i].copy

    def apply(w: World) -> World:
        return _put(w, i, replace(w.workers[i], copy=False, answer=answer))

    return Action(f"refuse_{answer}_{i}", guard, apply)


def _finish(i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.workers[i].running

    def apply(w: World) -> World:
        return _put(w, i, replace(w.workers[i], running=False, answer="completed"))

    return Action(f"finish_{i}", guard, apply)


def _refuse_late(rules: Rules, i: int) -> Action[World]:
    """The handler says ``busy`` after it did a part of the task."""

    def guard(w: World) -> bool:
        return not rules.refuses_before_work and w.workers[i].running

    def apply(w: World) -> World:
        return _put(w, i, replace(w.workers[i], running=False, answer="busy"))

    return Action(f"refuse_late_{i}", guard, apply)


def _lose(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        worker = w.workers[i]
        pending = worker.copy or worker.running or worker.answer is not None
        return w.losses < rules.losses and pending and not worker.lost

    def apply(w: World) -> World:
        w = _put(w, i, replace(w.workers[i], lost=True))
        return replace(w, losses=w.losses + 1)

    return Action(f"lose_{i}", guard, apply)


# --- properties --------------------------------------------------------------


def _invariants() -> dict[str, Callable[[World], bool]]:
    def at_most_one_ran(w: World) -> bool:
        """The task ran on one worker or on none."""
        return _ran(w) <= 1

    def refused_means_nothing_ran(w: World) -> bool:
        """``busy`` and ``unroutable`` say that no worker ran the task."""
        return w.outcome not in REFUSALS or _ran(w) == 0

    return {
        "at-most-one-ran": at_most_one_ran,
        "refused-means-nothing-ran": refused_means_nothing_ran,
    }


def work_model(rules: Rules | None = None) -> Model[World]:
    """One call of ``work`` under ``rules``."""
    rules = rules or Rules()
    actions = [_offer(rules), _skip(rules), _no_one_left(rules), _expire(rules)]
    for i in range(rules.workers):
        actions += [
            _receive(rules, i),
            _run(i),
            _refuse(i, "busy"),
            _refuse(i, "unroutable"),
            _finish(i),
            _refuse_late(rules, i),
            _lose(rules, i),
        ]
    return Model(
        init=World(workers=(Worker(),) * rules.workers),
        actions=actions,
        invariants=_invariants(),
        terminal=lambda w: w.outcome is not None,
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(work_model(rules))


def main() -> int:
    print("=== the design: two workers ===")
    print(check_safety())

    print("\n=== three workers, two answers lost ===")
    print(check_safety(Rules(workers=3, losses=2)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
