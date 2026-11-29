"""The streamed body model: each property holds under the design and fails without its rule."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from musil import Model, assert_ok, assert_violates, check, explore, witness

from stream_body import Rules, World, check_arrives, check_safety, stream_body_model


@pytest.mark.parametrize(
    "rules",
    [Rules(), Rules(pieces=1, window=1), Rules(window=1), Rules(pieces=4, window=2, cuts=3)],
    ids=["design", "one-piece", "window-of-one", "larger"],
)
def test_the_design_keeps_every_invariant_and_arrives(rules: Rules) -> None:
    assert_ok(check_safety(rules))
    assert_ok(check_arrives(rules))


# States that the design reaches, by name.
REACHED: dict[str, Callable[[World], bool]] = {
    "goes-on-after-a-cut": lambda w: w.cuts == 1 and w.next == 2 and w.got == 2,
    "given-while-produced": lambda w: w.got == 1 and w.produced == 1,
    "producer-waits": lambda w: w.produced - w.first == 2 and w.produced < 3,
    "fails-after-a-restart": lambda w: w.failed and w.restarts == 1,
    "starts-again-after-a-restart": lambda w: w.restarts == 1 and w.whole,
}


@pytest.mark.parametrize("name", REACHED)
def test_the_design_reaches(name: str) -> None:
    assert witness(explore(stream_body_model(Rules())), REACHED[name]) is not None


@pytest.mark.parametrize(
    ("rules", "invariant"),
    [
        (Rules(keeps_until_taken=False), "fails-only-after-restart"),
        (Rules(waits_for_offset=False), "no-hole"),
        (Rules(refuses_hole=False), "no-hole"),
        (Rules(ends_on_last=False), "whole-is-whole"),
    ],
    ids=["drops-when-sent", "no-wait", "takes-a-hole", "cut-is-the-end"],
)
def test_without_a_rule_its_property_fails(rules: Rules, invariant: str) -> None:
    model = stream_body_model(rules)
    only = Model(
        init=model.init,
        actions=model.actions,
        invariants={invariant: model.invariants[invariant]},
        terminal=model.terminal,
    )
    assert_violates(check(only), invariant=invariant)
