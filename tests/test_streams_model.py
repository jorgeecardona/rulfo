"""The streams model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from musil import Model, assert_ok, assert_violates, check, explore, witness

from streams import Rules, World, check_completes, check_safety, streams_model


def test_the_design_keeps_every_invariant_and_completes() -> None:
    assert_ok(check_safety(Rules()))
    assert_ok(check_completes(Rules()))


# States that the design reaches, by name.
REACHED: dict[str, Callable[[World], bool]] = {
    "end-before-a-reply": lambda w: w.early_end and w.got < 2,
    "stopped-before-it-started": lambda w: w.stop_read and not w.running and w.replies == 0,
    "completed": lambda w: w.completed,
}


@pytest.mark.parametrize("name", REACHED)
def test_the_design_reaches(name: str) -> None:
    assert witness(explore(streams_model(Rules())), REACHED[name]) is not None


@pytest.mark.parametrize(
    ("rules", "invariant"),
    [
        (Rules(waits_for_clock=False), "clock-first"),
        (Rules(stop_follows=False), "stop-holds"),
        (Rules(end_counts=False), "completed-is-whole"),
    ],
    ids=["no-clock", "stop-overtakes", "end-overtakes"],
)
def test_without_a_rule_its_property_fails(rules: Rules, invariant: str) -> None:
    model = streams_model(rules)
    only = Model(
        init=model.init,
        actions=model.actions,
        invariants={invariant: model.invariants[invariant]},
        terminal=model.terminal,
    )
    assert_violates(check(only), invariant=invariant)


def test_dropping_an_early_end_leaves_a_request_that_never_completes() -> None:
    assert not check_completes(Rules(keeps_early_end=False)).ok
