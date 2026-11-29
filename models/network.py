"""Model of the newest value over a network that loses, reorders and repeats messages.

It is the first model for a connection without one ordered stream (UDP, or QUIC datagrams). rulfo
has no such connection yet: the rules here are a design, not a description of the code.
``Rules()`` is the design. Every other value of a field switches one rule off, and a test shows
which property then fails.

The network is ``musil.channels``: any message in flight can arrive next, can be dropped, and can
arrive more than once. A message that is sent again while it is in flight is one message.

A holder changes a value ``versions`` times and sends each version. A watcher keeps one version and
answers each message with the version it has.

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
    - ``lossy``, ``duplicating``: what the network does besides reordering.
    """

    versions: int = 3
    takes_only_higher: bool = True
    resends: bool = True
    lossy: bool = True
    duplicating: bool = True


@dataclass(frozen=True)
class World:
    """The holder, the watcher and the messages in flight. Version 0 is "no value yet"."""

    version: int = 0  # the holder's newest
    answered: int = 0  # the highest version the holder read in an answer
    got: int = 0  # the watcher's
    values: frozenset[object] = frozenset()  # holder to watcher
    answers: frozenset[object] = frozenset()  # watcher to holder
    went_back: bool = False


def _put_values(w: World, values: frozenset[object]) -> World:
    return replace(w, values=values)


def _put_answers(w: World, answers: frozenset[object]) -> World:
    return replace(w, answers=answers)


def _change(rules: Rules) -> Action[World]:
    def apply(w: World) -> World:
        version = w.version + 1
        return replace(w, version=version, values=w.values | {version})

    return Action("change", lambda w: w.version < rules.versions, apply, fair="weak")


def _resend(rules: Rules) -> Action[World]:
    def guard(w: World) -> bool:
        return rules.resends and w.answered < w.version and w.version not in w.values

    return Action("resend", guard, lambda w: replace(w, values=w.values | {w.version}), fair="weak")


def _take(rules: Rules) -> Callable[[World, object], World]:
    def deliver(w: World, message: object) -> World:
        version = cast("int", message)
        taken = version > w.got or not rules.takes_only_higher
        got = version if taken else w.got
        return replace(w, got=got, went_back=w.went_back or got < w.got, answers=w.answers | {got})

    return deliver


def _read_answer(w: World, message: object) -> World:
    return replace(w, answered=max(w.answered, cast("int", message)))


def _invariants() -> dict[str, Callable[[World], bool]]:
    def never_goes_back(w: World) -> bool:
        """The watcher's version never gets lower."""
        return not w.went_back

    def answers_are_true(w: World) -> bool:
        """The holder never believes that the watcher has a version that it does not have."""
        return w.answered <= w.got

    return {"never-goes-back": never_goes_back, "answers-are-true": answers_are_true}


def network_model(rules: Rules | None = None) -> Model[World]:
    """One holder and one watcher of one key under ``rules``."""
    rules = rules or Rules()
    messages = range(rules.versions + 1)
    actions = [_change(rules), _resend(rules)]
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
        terminal=lambda w: w.version == rules.versions,
    )


def check_safety(rules: Rules | None = None) -> Result[World]:
    """Check every invariant in every reachable state."""
    return check(network_model(rules))


def check_arrives(rules: Rules | None = None) -> LivenessResult[World]:
    """The watcher ends with the last version, on a network that does not lose a message for ever.

    A message that is in flight again and again arrives at some point (strong fairness of each
    delivery). Without that, no protocol gets anything through.
    """
    rules = rules or Rules()
    model = network_model(rules)
    deliveries = [a.name for a in model.actions or () if ":deliver:" in a.name]
    return check_liveness(
        model,
        goal=lambda w: w.got == rules.versions,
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
