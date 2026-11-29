"""Model of a quorum: one task to several parties, done when enough of them completed it.

``rulfo`` has no such call yet: the rules here are the design, checked before the code.
``Rules()`` is the design. Every other value of a field switches one rule off, and a test shows
which property then fails.

Each party gets its own request, all with one deadline, so nothing new goes on the wire. What one
request does on a connection is checked in ``request_reply.py``: here an answer can only be lost.
The rules are in ``docs/model.md``.

Run: python models/quorum.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from musil import Action, LivenessResult, Model, Result, check, check_liveness

type Answer = Literal["completed", "busy", "unroutable"]
type Outcome = Literal["reached", "unreachable", "expired"]
# What the call knows of one party. "unknown": no answer, so it may have done the task or not.
type Known = Literal["completed", "refused", "unknown"]


@dataclass(frozen=True)
class Rules:
    """Which rules are on, the sizes and the faults of a run.

    - ``counts_completed_only``: only ``completed`` counts toward the number needed (rule Q2).
    - ``gives_up``: when the call gives up (rule Q3). ``"design"``: when more parties refused
      than can be spared. ``"early"``: as soon as all that can be spared did. ``"late"``: only when
      one more than that did.
    - ``ends_once``: an answer after the end changes nothing (rule Q5).
    - ``says_unknown``: a party without an answer is reported as unknown (rule Q6). False reports
      it as refused.
    - ``losses``: how many answers can be lost with their connection.
    """

    parties: int = 3
    need: int = 2
    counts_completed_only: bool = True
    gives_up: Literal["design", "early", "late"] = "design"
    ends_once: bool = True
    says_unknown: bool = True
    losses: int = 1


@dataclass(frozen=True)
class Party:
    """One party: its copy of the task, what it did, and its answer on the way."""

    waiting: bool = True  # it has not read its request
    running: bool = False
    answer: Answer | None = None
    finished: bool = False  # it completed the task
    refused: bool = False  # it did nothing and never will


@dataclass(frozen=True)
class World:
    """The call and the parties."""

    parties: tuple[Party, ...]
    seen: tuple[Answer | None, ...]  # the answer that the call read from each party
    outcome: Outcome | None = None
    report: tuple[Known, ...] | None = None  # what the call says of each party, with the outcome
    first: tuple[Outcome, tuple[Known, ...]] | None = None  # as the program got them
    losses: int = 0


def _put(w: World, i: int, party: Party) -> World:
    return replace(w, parties=(*w.parties[:i], party, *w.parties[i + 1 :]))


def _run(i: int) -> Action[World]:
    def apply(w: World) -> World:
        return _put(w, i, replace(w.parties[i], waiting=False, running=True))

    return Action(f"run_{i}", lambda w: w.parties[i].waiting, apply)


def _refuse(i: int, answer: Answer) -> Action[World]:
    def apply(w: World) -> World:
        party = replace(w.parties[i], waiting=False, answer=answer, refused=True)
        return _put(w, i, party)

    return Action(f"refuse_{answer}_{i}", lambda w: w.parties[i].waiting, apply)


def _finish(i: int) -> Action[World]:
    def apply(w: World) -> World:
        party = replace(w.parties[i], running=False, answer="completed", finished=True)
        return _put(w, i, party)

    return Action(f"finish_{i}", lambda w: w.parties[i].running, apply)


def _counted(rules: Rules, seen: tuple[Answer | None, ...]) -> tuple[int, int]:
    """The answers that count toward the number needed, and the refusals."""
    answers = [answer for answer in seen if answer is not None]
    refused = sum(answer != "completed" for answer in answers)
    counted = len(answers) - refused if rules.counts_completed_only else len(answers)
    return counted, refused


def _decide(rules: Rules, seen: tuple[Answer | None, ...]) -> Outcome | None:
    counted, refused = _counted(rules, seen)
    if counted >= rules.need:
        return "reached"
    limit = rules.parties - rules.need + {"early": -1, "design": 0, "late": 1}[rules.gives_up]
    return "unreachable" if refused > limit else None


def _known(rules: Rules, answer: Answer | None) -> Known:
    if answer is None:
        return "unknown" if rules.says_unknown else "refused"
    return "completed" if answer == "completed" else "refused"


def _end(rules: Rules, w: World, outcome: Outcome) -> World:
    report = tuple(_known(rules, answer) for answer in w.seen)
    return replace(w, outcome=outcome, report=report, first=w.first or (outcome, report))


def _receive(rules: Rules, i: int) -> Action[World]:
    def apply(w: World) -> World:
        answer = w.parties[i].answer
        w = _put(w, i, replace(w.parties[i], answer=None))
        if w.outcome is not None and rules.ends_once:
            return w
        w = replace(w, seen=(*w.seen[:i], answer, *w.seen[i + 1 :]))
        outcome = _decide(rules, w.seen) or w.outcome
        return w if outcome is None else _end(rules, w, outcome)

    return Action(f"receive_{i}", lambda w: w.parties[i].answer is not None, apply, fair="weak")


def _lose(rules: Rules, i: int) -> Action[World]:
    def guard(w: World) -> bool:
        return w.parties[i].answer is not None and w.losses < rules.losses

    def apply(w: World) -> World:
        w = _put(w, i, replace(w.parties[i], answer=None))
        return replace(w, losses=w.losses + 1)

    return Action(f"lose_{i}", guard, apply)


def _deadline(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        return _end(rules, w, "expired")

    return Action("deadline", lambda w: w.outcome is None, apply, fair="weak")


def _invariants(rules: Rules) -> dict[str, Callable[[World], bool]]:
    def reached_is_true(w: World) -> bool:
        """``reached`` means that the number needed completed the task."""
        return w.outcome != "reached" or sum(p.finished for p in w.parties) >= rules.need

    def unreachable_is_true(w: World) -> bool:
        """``unreachable`` means that the number needed can never complete it."""
        able = sum(not p.refused for p in w.parties)
        return w.outcome != "unreachable" or able < rules.need

    def refused_did_nothing(w: World) -> bool:
        """A party that the call reports as refused did nothing of the task and never will."""
        report = w.report or ()
        return all(w.parties[i].refused for i, known in enumerate(report) if known == "refused")

    def decided(w: World) -> bool:
        """When every party answered, the call has its outcome: it does not wait for more."""
        return w.outcome is not None or any(answer is None for answer in w.seen)

    def final(w: World) -> bool:
        """What the program got never changes."""
        return w.first is None or w.first == (w.outcome, w.report)

    return {
        "reached-is-true": reached_is_true,
        "unreachable-is-true": unreachable_is_true,
        "refused-did-nothing": refused_did_nothing,
        "decided": decided,
        "final": final,
    }


def quorum_model(rules: Rules | None = None) -> Model[World]:
    """One call to several parties under ``rules``."""
    rules = rules or Rules()
    actions = [_deadline(rules)]
    for i in range(rules.parties):
        actions += [
            _run(i),
            _refuse(i, "busy"),
            _refuse(i, "unroutable"),
            _finish(i),
            _receive(rules, i),
            _lose(rules, i),
        ]
    return Model(
        init=World(parties=(Party(),) * rules.parties, seen=(None,) * rules.parties),
        actions=actions,
        invariants=_invariants(rules),
        terminal=lambda w: w.outcome is not None,
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(quorum_model(rules))


def check_ends(rules: Rules | None = None) -> LivenessResult[World]:
    """The call ends: the deadline passes at some point."""
    return check_liveness(
        quorum_model(rules), goal=lambda w: w.outcome is not None, fair=["deadline"]
    )


def main() -> int:
    print("=== safety: 2 of 3 ===")
    print(check_safety())

    print("\n=== the call ends ===")
    print(check_ends())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
