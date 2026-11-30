"""Model of the newest value over a network that loses, reorders and repeats messages.

It is the first model for a connection without one ordered stream (UDP, or QUIC datagrams). rulfo
has no such connection yet: the rules here are a design, not a description of the code.
``Rules()`` is the design. Every other value of a field switches one rule off, and a test shows
which property then fails.

The network is ``musil.channels``: any message in flight can arrive next, can be dropped, and can
arrive more than once. A message that is sent again while it is in flight is one message.

A holder changes a value ``versions`` times and sends each version. It can restart, and then
counts its versions from 0 again. A watcher keeps one version and answers each message with the
version it has. A version is the number of the holder's start and the count within it (rule N3).

Run: python models/network.py
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import cast

from musil import Action, LivenessResult, Model, Result, check, check_liveness
from musil.channels import channel_actions


@dataclass(frozen=True)
class Rules:
    """Which rules are on, and what the network does.

    - ``takes_only_higher``: the watcher takes a version only when it is higher (rule N1).
    - ``resends``: the holder sends its newest version again until the watcher answered with it
      (rule N2).
    - ``counts_starts``: the watcher compares the number of the holder's start before the count
      (rule N3). False compares the counts alone.
    - ``restarts``: how often the holder can restart.
    - ``lossy``, ``duplicating``: what the network does besides reordering.
    """

    versions: int = 2
    takes_only_higher: bool = True
    resends: bool = True
    counts_starts: bool = True
    restarts: int = 1
    lossy: bool = True
    duplicating: bool = True


# The holder's start, then the count within it. A later pair is a newer version.
type Version = tuple[int, int]


@dataclass(frozen=True)
class World:
    """The holder, the watcher and the messages in flight. A count of 0 is "no value yet"."""

    start: int = 0  # of the holder
    count: int = 0  # of its newest version
    answered: Version | None = (0, 0)  # the highest it read in an answer, in this start
    got: Version = (0, 0)  # the watcher's
    values: frozenset[object] = frozenset()  # holder to watcher
    answers: frozenset[object] = frozenset()  # watcher to holder
    went_back: bool = False


def _put_values(w: World, values: frozenset[object]) -> World:
    return replace(w, values=values)


def _put_answers(w: World, answers: frozenset[object]) -> World:
    return replace(w, answers=answers)


def _change(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        count = w.count + 1
        return replace(w, count=count, values=w.values | {(w.start, count)})

    return Action("change", lambda w: w.count < rules.versions, apply, fair="weak")


def _restart(rules: Rules) -> Action[World]:
    """The holder restarts: it counts from 0 and knows nothing of the watcher."""

    def apply(w: World) -> World:
        return replace(w, start=w.start + 1, count=0, answered=None)

    return Action("restart", lambda w: w.start < rules.restarts, apply)


def _resend(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        newest = (w.start, w.count)
        behind = w.answered is None or w.answered < newest
        return rules.resends and behind and newest not in w.values

    def apply(w: World) -> World:
        return replace(w, values=w.values | {(w.start, w.count)})

    return Action("resend", guard, apply, fair="weak")


def _take(rules: Rules) -> Callable[[World, object], World]:
    def deliver(w: World, message: object) -> World:
        version = cast("Version", message)
        newer = version > w.got if rules.counts_starts else version[1] > w.got[1]
        got = version if newer or not rules.takes_only_higher else w.got
        return replace(w, got=got, went_back=w.went_back or got < w.got, answers=w.answers | {got})

    return deliver


def _read_answer(w: World, message: object) -> World:
    version = cast("Version", message)
    highest = version if w.answered is None else max(w.answered, version)
    return replace(w, answered=highest)


def _invariants() -> dict[str, Callable[[World], bool]]:
    def never_goes_back(w: World) -> bool:
        """The watcher's version never gets lower."""
        return not w.went_back

    return {"never-goes-back": never_goes_back}


def network_model(rules: Rules | None = None) -> Model[World]:
    """One holder and one watcher of one key under ``rules``."""
    rules = rules or Rules()
    messages = [
        (start, count) for start in range(rules.restarts + 1) for count in range(rules.versions + 1)
    ]
    actions = [_change(rules), _restart(rules), _resend(rules)]
    actions += channel_actions(
        messages=messages,
        get=lambda w: w.values,
        put=_put_values,
        deliver=_take(rules),
        lossy=rules.lossy,
        duplicating=rules.duplicating,
        name="value",
    )
    actions += channel_actions(
        messages=messages,
        get=lambda w: w.answers,
        put=_put_answers,
        deliver=_read_answer,
        lossy=rules.lossy,
        duplicating=rules.duplicating,
        name="answer",
    )
    return Model(
        init=World(),
        actions=actions,
        invariants=_invariants(),
        terminal=lambda w: w.count == rules.versions,
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(network_model(rules))


def check_arrives(rules: Rules | None = None) -> LivenessResult[World]:
    """After the last restart the watcher ends with the last version.

    It does on a network that does not lose a message for ever. A message that is in flight again and again arrives at some point (strong fairness of each
    delivery). Without that, no protocol gets anything through.
    """
    rules = rules or Rules()
    model = network_model(rules)
    deliveries = [a.name for a in model.actions or () if ":deliver:" in a.name]
    return check_liveness(
        model,
        goal=lambda w: w.got == (rules.restarts, rules.versions),
        leadsto_from=lambda w: w.start == rules.restarts,
        fair=["change", "resend"],
        fair_strong=deliveries,
    )


def main() -> int:
    print("=== safety: loss, reordering, repeats ===")
    print(check_safety())

    print("\n=== the watcher ends with the last version ===")
    print(check_arrives())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
