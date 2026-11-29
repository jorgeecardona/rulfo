"""The stored queue model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from musil import Model, assert_ok, assert_violates, check, explore, witness

from stored_queue import Rules, World, check_arrives, check_safety, stored_queue_model


@pytest.mark.parametrize(
    "rules",
    [Rules(), Rules(messages=1, cuts=3, restarts=2, forgets=2), Rules(cuts=0, restarts=0)],
    ids=["design", "one-message", "no-cuts"],
)
def test_the_design_keeps_every_invariant_and_arrives(rules: Rules) -> None:
    assert_ok(check_safety(rules))
    assert_ok(check_arrives(rules))


# States that the design reaches, by name.
REACHED: dict[str, Callable[[World], bool]] = {
    "runs-twice-after-a-forget": lambda w: w.forgets == 1 and w.messages[0].ran == 2,
    "stored-after-a-restart": lambda w: (
        w.restarts == 1 and w.messages[0].stored and not w.messages[0].memory
    ),
    "ran-but-still-stored": lambda w: w.messages[0].ran == 1 and w.messages[0].stored,
    "second-before-first": lambda w: w.messages[1].ran == 1 and w.messages[0].ran == 0,
}


@pytest.mark.parametrize("name", REACHED)
def test_the_design_reaches(name: str) -> None:
    assert witness(explore(stored_queue_model(Rules(messages=2))), REACHED[name]) is not None


@pytest.mark.parametrize(
    ("rules", "invariant"),
    [
        (Rules(stores_first=False), "never-lost"),
        (Rules(removes_on_answer=False), "never-lost"),
        (Rules(keeps_ids=False, forgets=0), "runs-once"),
    ],
    ids=["stores-later", "removes-when-sent", "no-ids"],
)
def test_without_a_rule_its_property_fails(rules: Rules, invariant: str) -> None:
    model = stored_queue_model(rules)
    only = Model(
        init=model.init,
        actions=model.actions,
        invariants={invariant: model.invariants[invariant]},
        terminal=model.terminal,
    )
    assert_violates(check(only), invariant=invariant)


def test_without_a_resend_a_lost_message_never_runs() -> None:
    assert_violates(check_arrives(Rules(resends=False)), kind="p-unreachable")
